"""
BugEnricher : troncature, retry unique, etat "incomplet" distinct de "0 bug", trace sans contenu.

Aucun reseau : httpx.post est remplace par un faux derriere le vrai client OpenAI-compatible
(ChainClient). Contenus 100 % fictifs.
"""

import json

import httpx
import pytest

import llm_client
from aggregators.business_aggregator import BusinessAggregator
from analyzers.bug_enricher import BugEnricher
from generators.business_doc_generator import BusinessDocGenerator
from ir.schema import BUG_GRID_INCOMPLETE_LABEL, create_ir

TOKEN = "tok-SECRET-456"
PROMPT_MARK = "PROMPT_MARK_Zk3"
REPLY_MARK = "REPLY_MARK_Qw8"
REASONING_MARK = "REASONING_MARK_Lp5"
PHP = f"<?php\nclass Demo {{\n    public function run($a) {{ return $a; }} // {PROMPT_MARK}\n}}\n"

ONE_BUG = json.dumps({"bugs": [{
    "category": "STRPOS_LOOSE", "severity": "high", "method": "run",
    "fragment": "if (strpos($a, 'x'))", "description": "Comparaison lache.", "fix": "Utiliser !== false.",
}]})
ZERO_BUG = json.dumps({"bugs": []})


def _body(content="", finish="stop", reasoning="", out_tokens=100):
    message = {"role": "assistant", "content": content}
    if reasoning:
        message["reasoning_content"] = reasoning
    return {
        "model": "qwen-test",
        "choices": [{"index": 0, "message": message, "finish_reason": finish}],
        "usage": {"prompt_tokens": 2000, "completion_tokens": out_tokens},
    }


TRUNCATED = _body("", "length", reasoning=REASONING_MARK * 500, out_tokens=6000)


@pytest.fixture
def served(monkeypatch, tmp_path):
    """Sert les reponses dans l'ordre a travers le vrai client ; expose payloads et fichier de trace."""
    for var in ("ROSETTA_LLM_MAX_TOKENS_BUGCHECK", "ROSETTA_LLM_MAX_TOKENS_CAP", "ROSETTA_LLM_MAX_TOKENS"):
        monkeypatch.delenv(var, raising=False)
    state = type("State", (), {})()
    state.bodies, state.payloads = [], []
    state.trace = tmp_path / "llm_calls.log"
    monkeypatch.setattr(llm_client, "_TRACE_FILE", str(state.trace))

    def fake_post(url, *, json, headers, timeout):
        state.payloads.append(json)
        body = state.bodies[min(len(state.payloads), len(state.bodies)) - 1]
        return httpx.Response(200, json=body, request=httpx.Request("POST", url))

    monkeypatch.setattr(llm_client.httpx, "post", fake_post)
    backend = llm_client._OpenAICompatMessages(
        base_url="http://llm.invalid", path="/chat/completions",
        get_token=lambda: TOKEN, flatten_system=True, min_max_tokens=2500,
    )
    monkeypatch.setattr(llm_client, "make_client",
                        lambda: llm_client.ChainClient([("openrama", backend)]))
    return state


def _run(served, *bodies):
    served.bodies = list(bodies)
    ir = create_ir("Demo.php", "Demo")
    enricher = BugEnricher()
    enricher.enrich(ir, PHP)
    return ir, enricher


# --- 1. Troncature : retry puis succes -------------------------------------

def test_length_triggers_one_retry_with_higher_budget_then_succeeds(served):
    ir, enricher = _run(served, TRUNCATED, _body(ONE_BUG, "stop", out_tokens=3000))

    assert len(served.payloads) == 2
    assert served.payloads[1]["max_tokens"] > served.payloads[0]["max_tokens"]
    assert ir.bug_check_status == "complete"
    assert [b.method_name for b in ir.bug_findings] == ["run"]
    assert enricher.retried_chunks == 1 and enricher.incomplete_chunks == 0
    assert enricher.usage.output_tokens == 6000 + 3000  # le retry est comptabilise


def test_retry_budget_never_exceeds_cap(served, monkeypatch):
    monkeypatch.setenv("ROSETTA_LLM_MAX_TOKENS_CAP", "7000")
    _run(served, TRUNCATED, _body(ONE_BUG))
    assert [p["max_tokens"] for p in served.payloads] == [6000, 7000]


def test_no_pointless_retry_when_budget_is_already_at_cap(served, monkeypatch):
    monkeypatch.setenv("ROSETTA_LLM_MAX_TOKENS_CAP", "6000")
    ir, _ = _run(served, TRUNCATED, _body(ONE_BUG))
    assert len(served.payloads) == 1
    assert ir.bug_check_status == "incomplete"


# --- 2. Echec persistant : "incomplet", jamais "0 bug" ----------------------

def test_persistent_truncation_is_incomplete_not_zero_bug(served):
    ir, enricher = _run(served, TRUNCATED, TRUNCATED)

    assert len(served.payloads) == 2  # un seul retry
    assert ir.bug_check_status == "incomplete"
    assert ir.bug_check_failed_chunks == 1
    assert ir.bug_findings == []
    assert ir.bug_check_label() == BUG_GRID_INCOMPLETE_LABEL
    assert "0 bug" not in ir.bug_check_label()


def test_empty_content_with_stop_is_incomplete(served):
    ir, _ = _run(served, _body("", "stop"), _body("", "stop"))
    assert ir.bug_check_status == "incomplete"


def test_unparsable_json_is_incomplete_not_zero_bug(served):
    ir, _ = _run(served, _body(REPLY_MARK + " pas du json", "stop"), _body("{tronque", "stop"))
    assert ir.bug_check_status == "incomplete"
    assert ir.bug_findings == []


def test_reports_and_aggregate_carry_the_incomplete_state(served):
    ir, _ = _run(served, TRUNCATED, TRUNCATED)

    summary = BusinessDocGenerator().generate_flags_summary(ir)
    assert BUG_GRID_INCOMPLETE_LABEL in summary
    assert "0 bug" not in summary

    insights = BusinessAggregator().aggregate([ir])
    assert insights.bug_grid_incomplete == ["Demo"]
    assert insights.bug_grid_run == 1


# --- 3. Reponse valide sans bug : reste "0 bug" ------------------------------

def test_valid_response_with_zero_bug_stays_zero_bug(served):
    ir, enricher = _run(served, _body(ZERO_BUG, "stop"))

    assert len(served.payloads) == 1  # pas de retry
    assert ir.bug_check_status == "complete"
    assert ir.bug_check_label() == "0 bug(s)"
    assert enricher.retried_chunks == 0 and enricher.incomplete_chunks == 0

    insights = BusinessAggregator().aggregate([ir])
    assert insights.bug_grid_incomplete == [] and insights.bug_grid_run == 1


# --- Plancher dedie a la grille --------------------------------------------

def test_bugcheck_floor_default_and_override(served, monkeypatch):
    _run(served, _body(ZERO_BUG))
    assert served.payloads[0]["max_tokens"] == 6000

    served.payloads.clear()
    monkeypatch.setenv("ROSETTA_LLM_MAX_TOKENS_BUGCHECK", "4000")
    _run(served, _body(ZERO_BUG))
    assert served.payloads[0]["max_tokens"] == 4000


def test_bugcheck_floor_is_bounded_by_cap(monkeypatch):
    monkeypatch.setenv("ROSETTA_LLM_MAX_TOKENS_BUGCHECK", "9000")
    monkeypatch.setenv("ROSETTA_LLM_MAX_TOKENS_CAP", "5000")
    assert llm_client.bugcheck_max_tokens() == 5000


def test_other_calls_keep_the_2500_floor(served, monkeypatch):
    monkeypatch.setenv("ROSETTA_LLM_MAX_TOKENS_BUGCHECK", "6000")
    backend = llm_client._OpenAICompatMessages(
        base_url="http://llm.invalid", path="/chat/completions",
        get_token=lambda: TOKEN, min_max_tokens=llm_client._env_int("ROSETTA_LLM_MAX_TOKENS", 2500),
    )
    served.bodies = [_body("{}")]
    backend.create(model="m", max_tokens=450, system="s", messages=[{"role": "user", "content": "q"}])
    assert served.payloads[0]["max_tokens"] == 2500


# --- 4. llm_calls.log : longueurs, backend, modele, finish_reason seulement ---

def test_trace_log_contains_no_prompt_reply_reasoning_or_token(served):
    _run(served,
         _body(REPLY_MARK + " pas du json", "length", reasoning=REASONING_MARK * 50),
         _body("", "length", reasoning=REASONING_MARK * 50))

    raw = served.trace.read_text(encoding="utf-8")
    for secret in (PROMPT_MARK, REPLY_MARK, REASONING_MARK, TOKEN, "Demo", "strpos"):
        assert secret not in raw

    lines = raw.strip().splitlines()
    assert len(lines) == 2
    for line in lines:
        _, backend, model, tok_in, tok_out, finish, content_chars, reasoning_chars = line.split("\t")
        assert backend == "openrama" and model == "qwen-test" and finish == "length"
        assert all(v.isdigit() for v in (tok_in, tok_out, content_chars, reasoning_chars))

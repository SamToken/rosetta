"""
LLMEnricher : retry cible (un seul, budget double) et comptabilite honnete.

Client LLM factice, aucun reseau. Contenus 100 % fictifs.
"""

import json
import types

import pytest

import llm_client
from aggregators.business_aggregator import AggregatedInsights, BusinessAggregator
from analyzers.llm_enricher import LLMEnricher, TokenUsage
from ir.schema import Flag, FlagType, LLMInsight, create_ir
from services.audit_service import BatchResult, SingleFileResult

GOOD = json.dumps({"business_rule": "Le dossier est clos apres validation.",
                   "confidence": 0.7, "missing_context": None})
TRUNCATED = '{"business_rule": "Le dossier est clos apres validation du'


def _resp(text, finish_reason="stop", max_tokens_used=None):
    return types.SimpleNamespace(
        content=[types.SimpleNamespace(text=text)],
        usage=types.SimpleNamespace(input_tokens=100, output_tokens=10,
                                    cache_read_input_tokens=0, cache_creation_input_tokens=0),
        finish_reason=finish_reason,
        max_tokens_used=max_tokens_used,
    )


class FakeClient:
    def __init__(self, *responses):
        self._responses = list(responses)
        self.calls = []
        self.messages = types.SimpleNamespace(create=self._create)

    def _create(self, **kwargs):
        self.calls.append(kwargs)
        return self._responses[min(len(self.calls), len(self._responses)) - 1]


@pytest.fixture
def make(monkeypatch):
    monkeypatch.delenv("ROSETTA_LLM_MAX_TOKENS_CAP", raising=False)

    def _make(*responses):
        client = FakeClient(*responses)
        monkeypatch.setattr(llm_client, "make_client", lambda: client)
        return LLMEnricher(), client
    return _make


def _flag():
    return Flag(id="flag_1", type=FlagType.MAGIC_VALUE, location="block_1",
                fragment="if ($etat == 'CLOS') { return true; }",
                question="Que signifie cet etat ?")


# --- Retry ------------------------------------------------------------------

def test_no_retry_when_response_ok(make):
    enricher, client = make(_resp(GOOD))
    insight = enricher._ask_llm(_flag())
    assert len(client.calls) == 1
    assert not insight.parse_failed and insight.confidence == 0.7
    assert enricher.usage.enriched_flags == 1 and enricher.usage.retried_flags == 0


@pytest.mark.parametrize("first", [
    _resp("", "stop"),
    _resp(GOOD, "length"),
    _resp(TRUNCATED, "length"),
    _resp("pas du json", "stop"),
])
def test_single_retry_with_doubled_max_tokens(make, first):
    enricher, client = make(first, _resp(GOOD))
    insight = enricher._ask_llm(_flag())
    assert len(client.calls) == 2
    assert client.calls[0]["max_tokens"] == 450
    assert client.calls[1]["max_tokens"] == 900
    assert not insight.parse_failed
    assert enricher.usage.retried_flags == 1 and enricher.usage.enriched_flags == 1
    assert enricher.usage.input_tokens == 200  # les deux appels sont comptes


def test_second_failure_is_recorded_as_error_without_third_call(make):
    enricher, client = make(_resp("", "length"), _resp("", "length"), _resp(GOOD))
    insight = enricher._ask_llm(_flag())
    assert len(client.calls) == 2
    assert insight.parse_failed and insight.is_parse_failed()
    assert insight.business_rule.startswith("[Erreur parsing LLM]")
    assert enricher.usage.parse_failed_flags == 1 and enricher.usage.enriched_flags == 0


def test_truncated_after_retry_is_flagged_not_counted_as_success(make):
    enricher, client = make(_resp(TRUNCATED, "length"), _resp(TRUNCATED, "length"))
    insight = enricher._ask_llm(_flag())
    assert len(client.calls) == 2
    assert insight.parse_failed
    assert insight.confidence == 0.1 and insight.missing_context is None
    assert insight.business_rule.startswith("Le dossier est clos")  # texte recupere conserve
    assert enricher.usage.parse_failed_flags == 1 and enricher.usage.enriched_flags == 0


def test_retry_starts_from_effective_budget_reported_by_backend(make):
    enricher, client = make(_resp("", "length", max_tokens_used=2500), _resp(GOOD))
    enricher._ask_llm(_flag())
    assert client.calls[1]["max_tokens"] == 5000


def test_retry_budget_is_capped(make, monkeypatch):
    monkeypatch.setenv("ROSETTA_LLM_MAX_TOKENS_CAP", "600")
    enricher, client = make(_resp("", "length"), _resp(GOOD))
    enricher._ask_llm(_flag())
    assert client.calls[1]["max_tokens"] == 600


def test_temperature_is_forwarded_only_when_given(make):
    enricher, client = make(_resp(GOOD), _resp(GOOD))
    enricher._ask_llm(_flag())
    enricher._ask_llm(_flag(), temperature=0)
    assert "temperature" not in client.calls[0]
    assert client.calls[1]["temperature"] == 0


def test_enrich_uses_temperature_zero(make):
    enricher, client = make(_resp(GOOD))
    ir = create_ir("DemoService.php", "DemoService")
    ir.flags = [_flag()]
    enricher.enrich(ir)
    assert client.calls[0]["temperature"] == 0


def test_system_prompt_is_unchanged(make):
    from analyzers.llm_enricher import SYSTEM_PROMPT
    enricher, client = make(_resp(GOOD))
    enricher._ask_llm(_flag())
    assert client.calls[0]["system"][0]["text"] == SYSTEM_PROMPT


# --- Comptabilite -----------------------------------------------------------

def test_is_parse_failed_supports_legacy_ir_without_field():
    legacy = LLMInsight(flag_id="f", business_rule="[Erreur parsing LLM] Reponse brute : ",
                        confidence=0.1)
    assert not legacy.parse_failed and legacy.is_parse_failed()
    assert not LLMInsight(flag_id="f", business_rule="ok", confidence=0.5).is_parse_failed()


def _file_result(insights, usage=TokenUsage()):
    ir = create_ir("DemoService.php", "DemoService")
    ir.llm_insights = insights
    return SingleFileResult(php_path=None, ir=ir, usage=usage, kb_coverage=None,
                            output_files={}, processing_time_seconds=0.0,
                            file_size_lines=1, llm_cost_usd=0.0)


def _insight(failed):
    return LLMInsight(flag_id="f", business_rule="x", confidence=0.5, parse_failed=failed)


def test_job_is_partial_when_any_insight_failed():
    ok, ko = _file_result([_insight(False)]), _file_result([_insight(False), _insight(True)])
    batch = BatchResult(php_paths=[], results=[ok, ko], insights=None,
                        global_audit_path=None, gaps_path=None, processing_time_seconds=0.0)
    assert (ok.status, ko.status) == ("success", "partial")
    assert batch.total_insights == 3 and batch.parse_failed_insights == 1
    assert batch.status == "partial"
    assert BatchResult([], [ok], None, None, None, 0.0).status == "success"
    assert _file_result([_insight(True)], usage=None).status == "no_llm"


def test_health_score_is_na_when_nothing_analyzed():
    assert BusinessAggregator._compute_health(AggregatedInsights()) is None
    empty = AggregatedInsights(controllers=["A"], total_actions=0, total_flags=0)
    assert BusinessAggregator._compute_health(empty) is None
    analyzed = AggregatedInsights(controllers=["A"], total_actions=2, total_flags=0)
    assert BusinessAggregator._compute_health(analyzed) == 100.0


def test_aggregate_usage_sums_new_counters():
    a = TokenUsage(retried_flags=1, parse_failed_flags=2)
    b = TokenUsage(retried_flags=3, parse_failed_flags=4)
    total = BusinessAggregator._aggregate_usage([a, b])
    assert (total.retried_flags, total.parse_failed_flags) == (4, 6)

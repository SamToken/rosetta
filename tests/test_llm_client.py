"""
llm_client : diagnostic, normalisation des messages, budget de tokens, thinking.

Aucun appel reseau : httpx.post est remplace par un faux. Contenus 100 % fictifs.
"""

import sys
import types

import httpx
import pytest

import llm_client
from llm_client import _OpenAICompatMessages, _normalize_messages

SECRET = "tok-SECRET-123"
SYSTEM = [{"type": "text", "text": "sys", "cache_control": {"type": "ephemeral"}}]


def _response(content="", finish_reason="stop", message_extra=None, usage=None):
    message = {"role": "assistant", "content": content, **(message_extra or {})}
    return {
        "model": "qwen-test",
        "choices": [{"index": 0, "message": message, "finish_reason": finish_reason}],
        "usage": usage or {"prompt_tokens": 4600, "completion_tokens": 450},
    }


@pytest.fixture
def post(monkeypatch):
    """Remplace httpx.post ; expose les payloads recus et la reponse a servir."""
    state = types.SimpleNamespace(payloads=[], headers=[], body=_response("{}"))

    def fake_post(url, *, json, headers, timeout):
        state.payloads.append(json)
        state.headers.append(headers)
        return httpx.Response(200, json=state.body, request=httpx.Request("POST", url))

    monkeypatch.setattr(llm_client.httpx, "post", fake_post)
    return state


def _backend(**kw):
    return _OpenAICompatMessages(
        base_url="http://llm.invalid", path="/chat/completions",
        get_token=lambda: SECRET, flatten_system=True, **kw,
    )


def _create(backend, **kw):
    args = dict(model="m", max_tokens=450, system=SYSTEM,
                messages=[{"role": "user", "content": "hello"}])
    args.update(kw)
    return backend.create(**args)


# --- Diagnostic -----------------------------------------------------------

def test_ok_response_exposes_diagnostics(post):
    post.body = _response('{"business_rule": "x"}', "stop")
    res = _create(_backend())
    assert res.content[0].text == '{"business_rule": "x"}'
    assert res.finish_reason == "stop"
    assert res.content_chars == len('{"business_rule": "x"}')
    assert res.reasoning_chars == 0
    assert res.usage.input_tokens == 4600 and res.usage.output_tokens == 450


def test_empty_content_with_length_and_reasoning(post):
    post.body = _response("", "length", {"reasoning_content": "r" * 300})
    res = _create(_backend())
    assert res.content[0].text == ""
    assert res.finish_reason == "length"
    assert res.content_chars == 0
    assert res.reasoning_chars == 300


@pytest.mark.parametrize("extra,expected", [
    ({"reasoning": "abcde"}, 5),
    ({"provider_specific_fields": {"reasoning": "abcde"}}, 5),
    ({"provider_specific_fields": None}, 0),
])
def test_reasoning_alternative_fields(post, extra, expected):
    post.body = _response("{}", "stop", extra)
    assert _create(_backend()).reasoning_chars == expected


def test_truncated_content_is_returned_as_is(post):
    post.body = _response('{"business_rule": "Le dossier est clos si', "length")
    res = _create(_backend())
    assert res.content[0].text.startswith('{"business_rule"')
    assert res.finish_reason == "length"


def test_null_content_becomes_empty_string(post):
    post.body = _response(None, "stop")
    assert _create(_backend()).content[0].text == ""


def test_model_without_pricing_has_zero_cost(post):
    from analyzers.llm_enricher import PRICING, TokenUsage
    post.body = _response("{}")
    res = _create(_backend())
    assert res.model == "qwen-test" and "qwen-test" not in PRICING
    usage = TokenUsage(input_tokens=res.usage.input_tokens, output_tokens=res.usage.output_tokens)
    assert usage.costs(res.model) == (0.0, 0.0, 0.0)
    assert usage.total_cost(res.model) == 0.0


# --- _trace ----------------------------------------------------------------

def test_trace_line_has_diagnostics_and_no_content(tmp_path, monkeypatch, post):
    trace = tmp_path / "calls.log"
    monkeypatch.setattr(llm_client, "_TRACE_FILE", str(trace))
    post.body = _response("CONFIDENTIEL", "length", {"reasoning_content": "r" * 7})
    llm_client._trace("openrama", _create(_backend()))
    line = trace.read_text(encoding="utf-8")
    fields = line.rstrip("\n").split("\t")
    assert fields[1:] == ["openrama", "qwen-test", "4600", "450", "length", "12", "7"]
    assert "CONFIDENTIEL" not in line and SECRET not in line


def test_trace_never_raises(monkeypatch):
    monkeypatch.setattr(llm_client, "_TRACE_FILE", "/proc/forbidden/dir/calls.log")
    llm_client._trace("x", object())  # res sans usage
    llm_client._trace("x", types.SimpleNamespace(
        usage=types.SimpleNamespace(input_tokens=1, output_tokens=1)))


def test_trace_handles_anthropic_like_response(tmp_path, monkeypatch):
    trace = tmp_path / "calls.log"
    monkeypatch.setattr(llm_client, "_TRACE_FILE", str(trace))
    res = types.SimpleNamespace(
        model="claude-x", stop_reason="end_turn",
        usage=types.SimpleNamespace(input_tokens=3, output_tokens=2))
    llm_client._trace("anthropic", res)
    assert trace.read_text().rstrip("\n").split("\t")[1:] == [
        "anthropic", "claude-x", "3", "2", "end_turn", "-", "-"]


# --- _normalize_messages ---------------------------------------------------

def test_normalize_leaves_string_content_untouched():
    msgs = [{"role": "user", "content": "texte", "cache_control": {"type": "ephemeral"}}]
    out = _normalize_messages(msgs)
    assert out == msgs and out[0] is msgs[0]


def test_normalize_converts_block_list_and_strips_cache_control():
    msgs = [{"role": "user", "content": [
        {"type": "text", "text": "a", "cache_control": {"type": "ephemeral"}},
        {"type": "text", "text": "b"},
    ]}]
    out = _normalize_messages(msgs)
    assert out == [{"role": "user", "content": "a\nb"}]
    assert isinstance(msgs[0]["content"], list)  # entree non mutee


def test_block_list_message_is_sent_as_string(post):
    msgs = [{"role": "user", "content": [{"type": "text", "text": "q", "cache_control": {}}]}]
    _create(_backend(), messages=msgs)
    sent = post.payloads[0]["messages"]
    assert sent[1] == {"role": "user", "content": "q"}
    assert sent[0] == {"role": "system", "content": "sys"}


# --- Budget de tokens, thinking, temperature -------------------------------

def test_max_tokens_floor_applies_to_openrama(post, monkeypatch):
    monkeypatch.setenv("OPENRAMA_URL", "http://llm.invalid")
    monkeypatch.setenv("OPENRAMA_TOKEN", SECRET)
    monkeypatch.setenv("OPENRAMA_MODEL", "qwen-test")
    monkeypatch.delenv("ROSETTA_LLM_MAX_TOKENS", raising=False)
    monkeypatch.delenv("OPENRAMA_DISABLE_THINKING", raising=False)
    backend = llm_client._build_openrama()

    res = _create(backend, max_tokens=450)
    assert post.payloads[-1]["max_tokens"] == 2500 and res.max_tokens_used == 2500
    _create(backend, max_tokens=5000)  # l'appelant plus haut gagne (retry)
    assert post.payloads[-1]["max_tokens"] == 5000
    assert "chat_template_kwargs" not in post.payloads[-1]

    monkeypatch.setenv("ROSETTA_LLM_MAX_TOKENS", "1234")
    _create(llm_client._build_openrama(), max_tokens=450)
    assert post.payloads[-1]["max_tokens"] == 1234


def test_invalid_env_max_tokens_falls_back_to_default(monkeypatch):
    monkeypatch.setenv("ROSETTA_LLM_MAX_TOKENS", "abc")
    assert llm_client._env_int("ROSETTA_LLM_MAX_TOKENS", 2500) == 2500


def test_okapi_style_backend_keeps_caller_max_tokens(post):
    _create(_backend(), max_tokens=450)
    assert post.payloads[0]["max_tokens"] == 450


def test_disable_thinking_adds_chat_template_kwargs(post, monkeypatch):
    monkeypatch.setenv("OPENRAMA_URL", "http://llm.invalid")
    monkeypatch.setenv("OPENRAMA_TOKEN", SECRET)
    monkeypatch.setenv("OPENRAMA_MODEL", "qwen-test")
    monkeypatch.setenv("OPENRAMA_DISABLE_THINKING", "true")
    _create(llm_client._build_openrama())
    assert post.payloads[0]["chat_template_kwargs"] == {"enable_thinking": False}


def test_temperature_forwarded_only_when_given(post):
    _create(_backend())
    assert "temperature" not in post.payloads[0]
    _create(_backend(), temperature=0)
    assert post.payloads[1]["temperature"] == 0


def test_anthropic_backend_drops_temperature(monkeypatch):
    seen = {}
    fake = types.ModuleType("anthropic")
    fake.Anthropic = lambda: types.SimpleNamespace(
        messages=types.SimpleNamespace(create=lambda **kw: seen.update(kw) or "ok"))
    monkeypatch.setitem(sys.modules, "anthropic", fake)
    assert llm_client._AnthropicBackend().create(model="m", max_tokens=450, temperature=0) == "ok"
    assert seen == {"model": "m", "max_tokens": 450}


def test_escalated_max_tokens_doubles_and_caps(monkeypatch):
    monkeypatch.delenv("ROSETTA_LLM_MAX_TOKENS_CAP", raising=False)
    assert llm_client.escalated_max_tokens(450) == 900
    assert llm_client.escalated_max_tokens(5000) == 8000
    monkeypatch.setenv("ROSETTA_LLM_MAX_TOKENS_CAP", "3000")
    assert llm_client.escalated_max_tokens(2500) == 3000
    assert llm_client.escalated_max_tokens(4000) == 4000  # jamais sous la valeur courante

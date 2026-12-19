"""Rosetta - Client LLM : OpenRama, passerelle LiteLLM (token Okapi) ou API Anthropic directe.

`make_client()` retourne un objet exposant `.messages.create(...)` au format Anthropic.
Ordre par defaut : openrama -> okapi -> anthropic (surchargeable via LLM_PROVIDERS).

Variables optionnelles (OpenRama uniquement ; Anthropic inchange) :
- ROSETTA_LLM_MAX_TOKENS (defaut 2500) : plancher de max_tokens envoye a OpenRama.
- OPENRAMA_DISABLE_THINKING (defaut false) : ajoute chat_template_kwargs.enable_thinking=false
  au payload. Champ dependant du serveur (vLLM/template) : il peut etre ignore.
Variable de retry (enrichissement) : ROSETTA_LLM_MAX_TOKENS_CAP (defaut 8000), voir escalated_max_tokens().
Variable de la grille de bugs (--bug-check) : ROSETTA_LLM_MAX_TOKENS_BUGCHECK (defaut 6000), voir
bugcheck_max_tokens() ; utilisee uniquement par BugEnricher, bornee par ROSETTA_LLM_MAX_TOKENS_CAP.
Les autres appels gardent le plancher ROSETTA_LLM_MAX_TOKENS.
"""
import logging
import os
import sys
from datetime import datetime
from types import SimpleNamespace

import httpx

import config  # noqa: F401  charge .env dans os.environ

log = logging.getLogger("rosetta.llm")
_FAILURES = (httpx.TransportError, httpx.HTTPStatusError, EnvironmentError)
_TRACE_FILE = os.path.expanduser(
    os.environ.get("ROSETTA_LLM_LOG", "~/rosetta-data/llm_calls.log")
)


def _has(*keys: str) -> bool:
    return all(os.environ.get(k, "").strip() for k in keys)


def _env_int(name: str, default: int) -> int:
    try:
        value = int(os.environ.get(name, "").strip())
    except ValueError:
        return default
    return value if value > 0 else default


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name, "").strip().lower()
    if not raw:
        return default
    return raw in {"1", "true", "yes", "on"}


def openrama_configured() -> bool:
    return _has("OPENRAMA_URL", "OPENRAMA_TOKEN", "OPENRAMA_MODEL")


def okapi_configured() -> bool:
    return _has("OKAPI_URL", "OKAPI_CLIENT_ID", "OKAPI_CLIENT_SECRET", "LITELLM_GATAPE_URL")


def _flatten_system(system) -> str:
    """Anthropic: liste de blocs {type, text, cache_control} -> str simple pour vLLM/Qwen."""
    if isinstance(system, str):
        return system
    return "\n\n".join(
        (b.get("text", "") if isinstance(b, dict) else getattr(b, "text", ""))
        for b in system
    )


def _normalize_messages(messages: list) -> list:
    """Format Anthropic -> OpenAI : content en liste de blocs -> str, sans cache_control.

    Les messages dont content est deja une chaine sont laisses tels quels ; l'entree n'est pas mutee.
    """
    out = []
    for m in messages:
        content = m.get("content") if isinstance(m, dict) else None
        if not isinstance(content, list):
            out.append(m)
            continue
        parts = []
        for b in content:
            if isinstance(b, str):
                parts.append(b)
            elif isinstance(b, dict) and b.get("type", "text") == "text":
                parts.append(b.get("text", ""))
        out.append({k: v for k, v in m.items() if k != "cache_control"} | {"content": "\n".join(parts)})
    return out


class _OpenAICompatMessages:
    """Backend generique /chat/completions, expose l'interface Anthropic `.create()`."""

    def __init__(self, *, base_url, path, get_token, reset_token=None,
                 model_override=None, flatten_system=False, timeout=120,
                 min_max_tokens=None, extra_payload=None):
        self._url = f"{base_url.strip().rstrip('/')}{path}"
        self._get_token = get_token
        self._reset_token = reset_token
        self._model_override = model_override
        self._flatten = flatten_system
        self._timeout = timeout
        self._min_max_tokens = min_max_tokens
        self._extra_payload = extra_payload or {}

    def _post(self, payload: dict) -> httpx.Response:
        return httpx.post(
            self._url,
            json=payload,
            headers={"Authorization": f"Bearer {self._get_token()}"},
            timeout=self._timeout,
        )

    def create(self, *, model: str, max_tokens: int, system, messages: list,
               temperature=None, **_ignored):
        sys_content = _flatten_system(system) if self._flatten else system
        # Plancher de budget (OpenRama) : le modele de raisonnement consomme aussi ce budget.
        effective_max = max(max_tokens, self._min_max_tokens or 0)
        payload = {
            "model": self._model_override or model,
            "max_tokens": effective_max,
            "messages": [{"role": "system", "content": sys_content}, *_normalize_messages(messages)],
        }
        payload.update(self._extra_payload)
        if temperature is not None:
            payload["temperature"] = temperature
        resp = self._post(payload)
        if resp.status_code == 401 and self._reset_token:  # token expire (Okapi)
            self._reset_token()
            resp = self._post(payload)
        resp.raise_for_status()
        data = resp.json()

        u = data.get("usage") or {}
        cache_read = (u.get("prompt_tokens_details") or {}).get("cached_tokens") or 0
        cache_write = u.get("cache_creation_input_tokens") or 0
        choice = data["choices"][0]
        msg = choice.get("message") or {}
        text = msg.get("content") or ""
        reasoning = (
            msg.get("reasoning_content")
            or msg.get("reasoning")
            or (msg.get("provider_specific_fields") or {}).get("reasoning")
            or ""
        )
        return SimpleNamespace(
            model=data.get("model") or payload["model"],
            content=[SimpleNamespace(text=text)],
            finish_reason=choice.get("finish_reason"),
            max_tokens_used=effective_max,
            content_chars=len(text),
            reasoning_chars=len(reasoning if isinstance(reasoning, str) else str(reasoning)),
            usage=SimpleNamespace(
                input_tokens=max(0, (u.get("prompt_tokens") or 0) - cache_read - cache_write),
                output_tokens=u.get("completion_tokens") or 0,
                cache_read_input_tokens=cache_read,
                cache_creation_input_tokens=cache_write,
            ),
        )


def _build_openrama():
    token = os.environ["OPENRAMA_TOKEN"].strip()
    return _OpenAICompatMessages(
        base_url=os.environ["OPENRAMA_URL"],
        path="/chat/completions",          # pas de /v1 chez OpenRama
        get_token=lambda: token,           # token statique, pas de refresh
        model_override=os.environ["OPENRAMA_MODEL"].strip(),
        flatten_system=True,
        min_max_tokens=_env_int("ROSETTA_LLM_MAX_TOKENS", 2500),
        # Depend du serveur (vLLM/template du modele) : peut etre ignore sans erreur.
        extra_payload=(
            {"chat_template_kwargs": {"enable_thinking": False}}
            if _env_bool("OPENRAMA_DISABLE_THINKING") else None
        ),
    )


def _build_okapi():
    state = {"token": None}

    def get_token():
        if state["token"] is None:
            import okapi
            state["token"] = okapi.get_okapi_token()
        return state["token"]

    return _OpenAICompatMessages(
        base_url=os.environ["LITELLM_GATAPE_URL"],
        path="/v1/chat/completions",
        get_token=get_token,
        reset_token=lambda: state.update(token=None),
    )


class _AnthropicBackend:
    def __init__(self):
        self._client = None

    def create(self, **kwargs):
        kwargs.pop("temperature", None)  # comportement Anthropic historique conserve
        if self._client is None:
            import anthropic
            self._client = anthropic.Anthropic()
        return self._client.messages.create(**kwargs)


def _provider_order() -> list[str]:
    raw = os.environ.get("LLM_PROVIDERS", "openrama,okapi,anthropic")
    return [p.strip().lower() for p in raw.split(",") if p.strip()]


def _build_backends() -> list[tuple[str, object]]:
    backends = []
    for name in _provider_order():
        if name == "openrama" and openrama_configured():
            backends.append((name, _build_openrama()))
        elif name == "okapi" and okapi_configured():
            backends.append((name, _build_okapi()))
        elif name == "anthropic" and os.environ.get("ANTHROPIC_API_KEY", "").strip():
            backends.append((name, _AnthropicBackend()))
    return backends


def escalated_max_tokens(current: int) -> int:
    """Budget double pour le retry, plafonne par ROSETTA_LLM_MAX_TOKENS_CAP (defaut 8000)."""
    return min(current * 2, max(_env_int("ROSETTA_LLM_MAX_TOKENS_CAP", 8000), current))


def bugcheck_max_tokens() -> int:
    """max_tokens de la grille de bugs : ROSETTA_LLM_MAX_TOKENS_BUGCHECK (defaut 6000), borne par le CAP."""
    return min(
        _env_int("ROSETTA_LLM_MAX_TOKENS_BUGCHECK", 6000),
        _env_int("ROSETTA_LLM_MAX_TOKENS_CAP", 8000),
    )


def any_backend_configured() -> bool:
    """True si au moins un backend de LLM_PROVIDERS est utilisable (sans exiger ANTHROPIC_API_KEY)."""
    return bool(_build_backends())


def effective_model(requested: str) -> str:
    """Nom du modele reellement utilise en premier choix (pour les rapports)."""
    order = _provider_order()
    if order and order[0] == "openrama" and openrama_configured():
        return os.environ["OPENRAMA_MODEL"].strip()
    return requested


def _trace(name: str, res) -> None:
    """Une ligne par appel (tabulations) : heure, backend, modele reel, tokens in/out,
    finish_reason, content_chars, reasoning_chars. Longueurs uniquement, jamais le contenu.
    Ne doit jamais casser l'appel."""
    try:
        used = getattr(res, "model", None) or "?"
        u = res.usage
        finish = getattr(res, "finish_reason", None) or getattr(res, "stop_reason", None) or "-"
        content_chars = getattr(res, "content_chars", None)
        reasoning_chars = getattr(res, "reasoning_chars", None)
        line = (f"{datetime.now():%Y-%m-%d %H:%M:%S}\t{name}\t{used}\t"
                f"{getattr(u, 'input_tokens', 0)}\t{getattr(u, 'output_tokens', 0)}\t"
                f"{finish}\t"
                f"{'-' if content_chars is None else content_chars}\t"
                f"{'-' if reasoning_chars is None else reasoning_chars}\n")
        os.makedirs(os.path.dirname(_TRACE_FILE), exist_ok=True)
        with open(_TRACE_FILE, "a", encoding="utf-8") as f:
            f.write(line)
        log.info("backend=%s model=%s", name, used)
    except Exception:
        pass


class _ChainMessages:
    """Essaie les backends dans l'ordre ; un backend en echec est ecarte durablement."""

    def __init__(self, backends):
        if not backends:
            raise EnvironmentError("[Rosetta] Aucun backend LLM configure dans .env")
        self._backends = list(backends)

    def create(self, **kwargs):
        while True:
            name, backend = self._backends[0]
            try:
                res = backend.create(**kwargs)
                _trace(name, res)
                return res
            except _FAILURES as exc:
                if len(self._backends) == 1:
                    raise
                self._backends.pop(0)
                print(
                    f"  [llm] {name} indisponible ({type(exc).__name__}: {exc}) "
                    f"-> bascule sur {self._backends[0][0]}",
                    file=sys.stderr, flush=True,
                )


class ChainClient:
    def __init__(self, backends) -> None:
        self.messages = _ChainMessages(backends)


def make_client():
    """OpenRama / Okapi / Anthropic selon .env (ordre: LLM_PROVIDERS)."""
    backends = _build_backends()
    if backends:
        return ChainClient(backends)
    import anthropic
    return anthropic.Anthropic()
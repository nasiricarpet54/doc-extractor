"""Multi-provider AI layer for Doc Extractor (concept popups + translation).

The interactive book is NOT locked to Gemini: the server can use any of
the configured providers, and a single extraction can bring its own
custom provider (OpenAI-compatible base URL + key + model).

Providers
---------
* ``gemini`` — Google Gemini through its native ``generateContent``
  endpoint (``?key=`` auth, the same placement the registered connector
  uses). Default model ``gemini-3-flash-preview``. The OpenAI-compatible
  Gemini endpoint was tried and does NOT accept this key (it requires a
  Bearer header, and the connector's credential is only swapped in as a
  ``?key=`` query param), so the native path is the one that works.
* ``openai`` — OpenAI chat completions (Bearer). Default ``gpt-4o-mini``.
* ``openrouter`` — OpenRouter chat completions (Bearer, OpenAI-compatible).
  Default ``openai/gpt-4o-mini``. Requests carry ``HTTP-Referer`` +
  ``X-Title`` (Azmoonyar) so OpenRouter can attribute them.
* ``deepseek`` — DeepSeek chat completions (Bearer). Default
  ``deepseek-chat``.
* ``custom`` — any OpenAI-compatible endpoint, supplied per job.

Keys
----
Server keys come from environment variables (``GEMINI_API_KEY``,
``OPENAI_API_KEY``, ``OPENROUTER_API_KEY``, ``DEEPSEEK_API_KEY``,
``CUSTOM_AI_*``) — or from a
key saved once through the web panel (``save_key``), which lives in a
``ai_keys.json`` file on the server (mode 0600, never served, never
returned by any API, never written to job.json or logs). An env key
always wins over a saved one. A key supplied for one extraction only —
a custom provider's key, or a preset key typed without saving — lives
only in memory for that job. The bot never asks for a key (it only
picks among the server-configured providers).

``complete()`` is the single entry point: one chat call, JSON output,
up to 2 retries on 503/5xx or network errors (1s, then 3s). ANY 429
(quota or rate-limit, whatever the message says) fails immediately
with no retry — a dead quota will not recover in 1-3s, and retrying it
across many calls wastes minutes. Any failure raises
:class:`AIProviderError`; callers treat that as "no AI for this chapter"
and the extraction continues without it.

``complete_with_fallback()`` tries a list of providers in order and
fails over to the next one when a call fails; when every provider
fails it raises one :class:`AIProviderError` naming each provider and
its short failure reason (``all_failed`` is set on that error). The
Mini App Worker sends such a list with every extractor call
(``ai_providers`` form field, parsed by :func:`parse_providers_list`).
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
import urllib.error
from pathlib import Path
from urllib.request import Request, urlopen
from dataclasses import dataclass

logger = logging.getLogger("doc_extractor_ai")

__all__ = [
    "AIProviderError",
    "Provider",
    "complete",
    "complete_any",
    "complete_with_fallback",
    "configured_providers",
    "default_provider",
    "delete_saved_key",
    "list_providers",
    "list_all_providers",
    "parse_providers_list",
    "provider_from_spec",
    "resolve_provider",
    "save_key",
    "saved_keys",
    "short_reason",
]

GEMINI_BASE = "https://generativelanguage.googleapis.com/v1beta"
OPENAI_BASE = "https://api.openai.com/v1"
OPENROUTER_BASE = "https://openrouter.ai/api/v1"
DEEPSEEK_BASE = "https://api.deepseek.com/v1"

# OpenRouter asks for attribution headers on every request.
OPENROUTER_REFERER = "https://azmoonyar.bcshopir.ir"
OPENROUTER_TITLE = "Azmoonyar"

DEFAULT_MODELS = {
    "gemini": "gemini-3-flash-preview",
    "openai": "gpt-4o-mini",
    "openrouter": "openai/gpt-4o-mini",
    "deepseek": "deepseek-chat",
}

# Preset endpoints (base URL + transport), shared by the env-key presets
# and by a per-extraction key typed into the web panel.
PRESET_ENDPOINTS = {
    "gemini": (GEMINI_BASE, "gemini"),
    "openai": (OPENAI_BASE, "openai"),
    "openrouter": (OPENROUTER_BASE, "openai"),
    "deepseek": (DEEPSEEK_BASE, "openai"),
}

LABELS = {
    "gemini": "جمینای (Gemini)",
    "openai": "OpenAI",
    "openrouter": "OpenRouter",
    "deepseek": "DeepSeek",
    "custom": "سفارشی — آدرس بیس + کلید + مدل",
}

# Backoff between retries (seconds); kept module-level so tests can
# patch it out.
RETRY_DELAYS = (1.0, 3.0)


def keys_file() -> Path:
    """Where panel-saved keys live (overridable for tests)."""
    override = os.environ.get("AI_KEYS_FILE", "").strip()
    if override:
        return Path(override)
    return Path(__file__).resolve().parent.parent / "ai_keys.json"


def saved_keys() -> dict:
    """Panel-saved keys {provider_id: key}, or {} when none exist.

    Only preset ids are kept; a missing or unreadable file means no
    saved keys. The values are secrets: callers must never log or
    return them."""
    try:
        data = json.loads(keys_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {pid: key for pid, key in data.items()
            if pid in PRESET_ENDPOINTS and isinstance(key, str) and key}


def save_key(provider_id: str, api_key: str) -> None:
    """Save one preset provider's key on the server (panel: enter once).

    Only presets (gemini/openai/openrouter/deepseek) are savable — a custom
    provider needs its base URL and model on every extraction. The
    file is written atomically with mode 0600 and is never served.
    Raises ValueError for an unknown provider or an empty key."""
    provider_id = (provider_id or "").strip()
    api_key = (api_key or "").strip()
    if provider_id not in PRESET_ENDPOINTS:
        raise ValueError(f"unknown provider: {provider_id}")
    if not api_key:
        raise ValueError("empty key")
    path = keys_file()
    keys = saved_keys()
    keys[provider_id] = api_key
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(keys, ensure_ascii=False),
                   encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, path)


def delete_saved_key(provider_id: str) -> bool:
    """Remove a panel-saved key. Returns True when one was removed.

    An env key is untouched: deleting the saved key only falls back to
    the env key (or to no key)."""
    provider_id = (provider_id or "").strip()
    keys = saved_keys()
    if provider_id not in keys:
        return False
    del keys[provider_id]
    path = keys_file()
    if keys:
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(keys, ensure_ascii=False),
                       encoding="utf-8")
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, path)
    else:
        try:
            path.unlink()
        except OSError:
            pass
    return True


class AIProviderError(Exception):
    """The AI call failed (message is safe to log: never holds a key).

    ``all_failed`` is set on the error raised by
    :func:`complete_with_fallback` when every provider in the list
    failed — question jobs treat that as a hard failure with the
    (Persian) reason, instead of silently producing zero questions.
    """

    all_failed: bool = False


@dataclass
class Provider:
    """One AI endpoint. ``api_key`` is secret: it never appears in the
    repr, in logs, or in any persisted structure."""

    id: str
    label: str
    transport: str  # "gemini" (native) or "openai" (chat completions)
    base_url: str
    api_key: str
    model: str

    def __repr__(self) -> str:  # noqa: D105 - no key in repr, ever
        return (f"Provider(id={self.id!r}, label={self.label!r}, "
                f"transport={self.transport!r}, model={self.model!r})")


def _preset(provider_id: str, env_key: str, base_url: str,
            transport: str) -> Provider | None:
    key = os.environ.get(env_key, "").strip()
    if not key:
        # a key saved once through the web panel
        key = saved_keys().get(provider_id, "")
    if not key:
        return None
    model = os.environ.get(f"{provider_id.upper()}_MODEL", "").strip() \
        or DEFAULT_MODELS[provider_id]
    return Provider(id=provider_id, label=LABELS[provider_id],
                    transport=transport, base_url=base_url.rstrip("/"),
                    api_key=key, model=model)


def _custom_preset() -> Provider | None:
    base_url = os.environ.get("CUSTOM_AI_BASE_URL", "").strip()
    key = os.environ.get("CUSTOM_AI_API_KEY", "").strip()
    model = os.environ.get("CUSTOM_AI_MODEL", "").strip()
    if not (base_url and key and model):
        return None
    return Provider(id="custom", label=LABELS["custom"],
                    transport="openai", base_url=base_url.rstrip("/"),
                    api_key=key, model=model)


def configured_providers() -> list[Provider]:
    """Providers whose server key is configured (env vars only)."""
    out: list[Provider] = []
    for provider in (
        _preset("gemini", "GEMINI_API_KEY", GEMINI_BASE, "gemini"),
        _preset("openai", "OPENAI_API_KEY", OPENAI_BASE, "openai"),
        _preset("openrouter", "OPENROUTER_API_KEY", OPENROUTER_BASE,
                "openai"),
        _preset("deepseek", "DEEPSEEK_API_KEY", DEEPSEEK_BASE, "openai"),
        _custom_preset(),
    ):
        if provider is not None:
            out.append(provider)
    return out


def list_providers() -> list[dict]:
    """Public list for the bot: id + label only, no keys.

    Only server-configured providers plus ``custom`` (the bot never asks
    for a key, so it only ever offers providers that already work).
    ``custom`` is always offered: the user supplies its base URL, key
    and model per extraction (web panel only, never the bot)."""
    providers = [{"id": p.id, "label": p.label}
                 for p in configured_providers()]
    providers.append({"id": "custom", "label": LABELS["custom"]})
    return providers


def list_all_providers() -> list[dict]:
    """Every preset for the web panel, with whether the server already
    has a key for it. The panel offers all of them: a preset without a
    server key works when the user types its key for that one
    extraction (in-memory only, never stored)."""
    configured = {p.id for p in configured_providers()}
    saved = set(saved_keys())
    out = []
    for provider_id in ("gemini", "openai", "openrouter", "deepseek"):
        out.append({"id": provider_id, "label": LABELS[provider_id],
                    "configured": provider_id in configured,
                    "saved": provider_id in saved})
    out.append({"id": "custom", "label": LABELS["custom"],
                "configured": "custom" in configured,
                "saved": False})
    return out


def default_provider() -> Provider | None:
    """The first configured provider (Gemini first), or None."""
    providers = configured_providers()
    return providers[0] if providers else None


def resolve_provider(name: str | None,
                     custom: dict | None = None,
                     api_key: str | None = None) -> Provider | None:
    """Resolve a per-job provider choice.

    ``name`` is a preset id (``gemini``/``openai``/``openrouter``/
    ``deepseek``), ``custom`` (needs ``custom`` = {base_url, api_key,
    empty/None for the server default. ``api_key`` is a key typed into
    the web panel for one extraction: for a preset it overrides the
    server key (in-memory only, never stored); without it, the server
    key is used. Returns None when the choice cannot be satisfied
    (e.g. no key configured and none supplied)."""
    if name == "custom":
        custom = custom or {}
        base_url = str(custom.get("base_url") or "").strip()
        api_key = str(custom.get("api_key") or "").strip()
        model = str(custom.get("model") or "").strip()
        if not (base_url and api_key and model):
            return None
        return Provider(id="custom", label=LABELS["custom"],
                        transport="openai", base_url=base_url.rstrip("/"),
                        api_key=api_key, model=model)
    if name:
        key = str(api_key or "").strip()
        if key and name in PRESET_ENDPOINTS:
            base_url, transport = PRESET_ENDPOINTS[name]
            return Provider(id=name, label=LABELS[name],
                            transport=transport,
                            base_url=base_url.rstrip("/"),
                            api_key=key, model=DEFAULT_MODELS[name])
        for provider in configured_providers():
            if provider.id == name:
                return provider
        return None
    return default_provider()


def provider_from_spec(spec: dict) -> Provider | None:
    """Build one Provider from a caller-supplied spec dict.

    ``spec``: {id, type, api_key, base_url, model} — the shape the Mini
    App Worker sends inside ``ai_providers`` (and /api/ai-test sends
    for a single provider). ``type`` is gemini|openai|openrouter|
    deepseek|custom. A preset type uses its preset base URL unless
    ``base_url`` is supplied; ``custom`` requires a ``base_url``.
    Returns None when the spec is unusable (unknown type, or no
    ``api_key``/``model``). Never logs the key."""
    if not isinstance(spec, dict):
        return None
    ptype = str(spec.get("type") or "").strip().lower()
    api_key = str(spec.get("api_key") or "").strip()
    model = str(spec.get("model") or "").strip()
    base_url = str(spec.get("base_url") or "").strip()
    if not api_key or not model:
        return None
    if ptype == "gemini":
        base, transport = base_url or GEMINI_BASE, "gemini"
    elif ptype in ("openai", "openrouter", "deepseek"):
        base, transport = base_url or PRESET_ENDPOINTS[ptype][0], "openai"
    elif ptype == "custom":
        if not base_url:
            return None
        base, transport = base_url, "openai"
    else:
        return None
    pid = str(spec.get("id") or "").strip() or ptype
    label = LABELS.get(pid, LABELS.get(ptype, pid))
    return Provider(id=pid, label=label, transport=transport,
                    base_url=base.rstrip("/"), api_key=api_key, model=model)


def parse_providers_list(raw) -> list[Provider]:
    """Defensively parse an ``ai_providers`` JSON value into providers.

    Accepts a JSON string (the form field) or an already-decoded list.
    Bad JSON, a non-list, or wrong entry types yield [] — the caller
    then falls back to the env-configured default, never crashes.
    Entries missing ``api_key`` or ``model`` (or with an unknown type)
    are skipped. Keys are never logged."""
    if isinstance(raw, str):
        if not raw.strip():
            return []
        try:
            data = json.loads(raw)
        except (json.JSONDecodeError, ValueError):
            return []
    elif isinstance(raw, list):
        data = raw
    else:
        return []
    if not isinstance(data, list):
        return []
    out: list[Provider] = []
    for entry in data:
        if not isinstance(entry, dict):
            continue
        provider = provider_from_spec(entry)
        if provider is not None:
            out.append(provider)
    return out


def short_reason(message: str) -> str:
    """One short, user-facing reason for an AI failure (Persian where
    the cause is recognizable, else the raw message, truncated).

    Never returns a key: callers only ever pass error messages here."""
    msg = re.sub(r"\s+", " ", str(message or "")).strip()
    low = msg.lower()
    if "quota" in low or "سهمیه" in msg:
        return "سهمیه تمام شده است"
    if "429" in low or "too many requests" in low:
        return "محدودیت تعداد درخواست (429)"
    if "401" in low or "unauthenticated" in low \
            or "invalid api key" in low or "api key not valid" in low \
            or "incorrect api key" in low:
        return "کلید نامعتبر است"
    if "network error" in low or "urlopen error" in low \
            or "connection" in low or "timed out" in low:
        return "اتصال به ارائه‌دهنده برقرار نشد"
    if "overloaded" in low or "503" in low:
        return "ارائه‌دهنده موقتاً در دسترس نیست"
    return msg[:120] or "خطای نامشخص"


# ---------------------------------------------------------------------------
# one chat call
# ---------------------------------------------------------------------------

def _openai_payload(provider: Provider, system: str, user: str,
                    temperature: float) -> dict:
    return {
        "model": provider.model,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
        "temperature": temperature,
    }


def _openai_parse(payload: dict) -> str:
    try:
        return payload["choices"][0]["message"]["content"] or ""
    except (KeyError, IndexError, TypeError) as exc:
        raise AIProviderError("پاسخ هوش مصنوعی ناخوانا بود.") from exc


def _gemini_payload(system: str, user: str, temperature: float) -> dict:
    # Native generateContent: one text part (system + user), JSON output.
    return {
        "contents": [{"parts": [{"text": system + "\n\n" + user}]}],
        "generationConfig": {
            "temperature": temperature,
            "responseMimeType": "application/json",
        },
    }


def _gemini_parse(payload: dict) -> str:
    try:
        parts = payload["candidates"][0]["content"]["parts"]
        return "".join(p.get("text", "") for p in parts)
    except (KeyError, IndexError, TypeError) as exc:
        raise AIProviderError("پاسخ هوش مصنوعی ناخوانا بود.") from exc


class _Retryable(AIProviderError):
    """A failure worth retrying (429/503/5xx or network)."""

    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


def _post_json(url: str, payload: dict, headers: dict,
               timeout: float) -> dict:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = Request(url, data=data, method="POST")
    for key, value in headers.items():
        request.add_header(key, value)
    request.add_header("Content-Type", "application/json")
    try:
        with urlopen(request, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        try:
            detail = json.loads(exc.read().decode("utf-8", "replace"))
            err = detail.get("error", "") if isinstance(detail, dict) else ""
            if isinstance(err, dict):
                message = str(err.get("message", "") or "") or str(err)
            elif isinstance(err, str):
                message = err
            else:
                message = str(err)
            if not message.strip():
                message = f"HTTP {exc.code}"
        except Exception:  # noqa: BLE001 - non-JSON error body
            message = f"HTTP {exc.code}"
        raise _Retryable(message, exc.code) from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise _Retryable(f"network error: {exc}") from exc


def _is_retryable(exc: Exception) -> bool:
    # NOTE: 429 is deliberately NOT retryable — any 429 (quota or
    # rate-limit) fails immediately in complete() (see below). A dead
    # quota never recovers in 1-3s, and a rate limit is the provider's
    # signal to stop, not to hammer it twice more.
    if isinstance(exc, _Retryable):
        return exc.status is None or exc.status in (408, 500, 502,
                                                    503, 504)
    return False


def complete(provider: Provider, system: str, user: str,
             temperature: float = 0.2, timeout: float = 120.0) -> str:
    """One chat call; returns the model's text. Retries twice on
    503/5xx or network errors, then raises AIProviderError. ANY 429
    fails immediately with no retry: the old code only failed fast
    when the error message contained the word "quota", but some 429
    bodies carry no such word (a bare ``{"error": "..."}`` string, a
    plain "Rate limit exceeded", or a body that fails to parse and
    degrades to "HTTP 429") — those retried twice and, across a whole
    job, wasted minutes on a dead quota. The status code is the
    signal now; the message is only the human-readable reason."""
    if provider.transport == "gemini":
        url = (f"{provider.base_url}/models/{provider.model}"
               f":generateContent?key={provider.api_key}")
        payload = _gemini_payload(system, user, temperature)
        parse = _gemini_parse
        headers: dict = {}
    else:
        url = f"{provider.base_url}/chat/completions"
        payload = _openai_payload(provider, system, user, temperature)
        parse = _openai_parse
        headers = {"Authorization": f"Bearer {provider.api_key}"}
        if provider.id == "openrouter" \
                or provider.base_url.rstrip("/") == OPENROUTER_BASE:
            # OpenRouter attribution headers (no key ever goes here).
            headers["HTTP-Referer"] = OPENROUTER_REFERER
            headers["X-Title"] = OPENROUTER_TITLE
    last_exc: Exception | None = None
    for attempt in range(3):
        try:
            return parse(_post_json(url, payload, headers, timeout))
        except Exception as exc:  # noqa: BLE001 - retry policy below
            last_exc = exc
            if isinstance(exc, _Retryable) and exc.status == 429:
                # Fail fast on ANY 429 (quota or rate-limit, whatever
                # the message says): neither recovers in 1-3s, and the
                # fallback (if any) tries the next provider instead.
                break
            if attempt < 2 and _is_retryable(exc):
                logger.warning("AI call failed (%s), retry %d/2",
                               provider.id, attempt + 1)
                time.sleep(RETRY_DELAYS[attempt])
                continue
            break
    logger.warning("AI call failed for provider %s: %s",
                   provider.id, last_exc)
    raise AIProviderError(str(last_exc) if last_exc else "AI call failed")


def complete_with_fallback(providers: list[Provider], system: str,
                           user: str, temperature: float = 0.2,
                           timeout: float = 120.0) -> tuple[str, str]:
    """Try each provider in order; return (text, used_provider_id).

    A failed provider is skipped and the next one is tried. No sticky
    state: every call retries the full list in order. When ALL fail,
    raises AIProviderError (``all_failed`` set) with a clear Persian
    message naming each provider id and its short failure reason, e.g.
    «سهمیهٔ همهٔ ارائه‌دهنده‌ها تمام شد: gemini: ...؛ openrouter: ...».
    """
    providers = list(providers or [])
    if not providers:
        raise AIProviderError("هیچ ارائه‌دهنده‌ای برای هوش مصنوعی در "
                              "دسترس نیست.")
    failures: list[tuple[str, str]] = []
    for provider in providers:
        try:
            return complete(provider, system, user,
                            temperature=temperature, timeout=timeout), \
                provider.id
        except AIProviderError as exc:
            logger.warning("AI fallback: provider %s failed: %s",
                           provider.id, exc)
            failures.append((provider.id, short_reason(str(exc))))
    detail = "؛ ".join(f"{pid}: {reason}" for pid, reason in failures)
    if all("سهمیه" in reason for _, reason in failures):
        message = f"سهمیهٔ همهٔ ارائه‌دهنده‌ها تمام شد: {detail}"
    else:
        message = (f"همهٔ ارائه‌دهنده‌های هوش مصنوعی ناموفق بودند: "
                   f"{detail}")
    err = AIProviderError(message)
    err.all_failed = True
    raise err


def complete_any(provider_or_list, system: str, user: str,
                 temperature: float = 0.2, timeout: float = 120.0) -> str:
    """One chat call through a single Provider or a provider list.

    A list goes through :func:`complete_with_fallback` (failover in
    order); a single Provider (or None, which raises) goes through
    :func:`complete`. This is the dispatch every AI call site uses so
    a per-job provider list works the same as the env default."""
    if isinstance(provider_or_list, list):
        text, _ = complete_with_fallback(provider_or_list, system, user,
                                         temperature=temperature,
                                         timeout=timeout)
        return text
    return complete(provider_or_list, system, user,
                    temperature=temperature, timeout=timeout)

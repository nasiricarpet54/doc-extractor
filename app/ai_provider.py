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
* ``deepseek`` — DeepSeek chat completions (Bearer). Default
  ``deepseek-chat``.
* ``custom`` — any OpenAI-compatible endpoint, supplied per job.

Keys
----
Server keys come from environment variables (``GEMINI_API_KEY``,
``OPENAI_API_KEY``, ``DEEPSEEK_API_KEY``, ``CUSTOM_AI_*``) — or from a
key saved once through the web panel (``save_key``), which lives in a
``ai_keys.json`` file on the server (mode 0600, never served, never
returned by any API, never written to job.json or logs). An env key
always wins over a saved one. A key supplied for one extraction only —
a custom provider's key, or a preset key typed without saving — lives
only in memory for that job. The bot never asks for a key (it only
picks among the server-configured providers).

``complete()`` is the single entry point: one chat call, JSON output,
up to 2 retries on 429/503/5xx or network errors (1s, then 3s). Any
failure raises :class:`AIProviderError`; callers treat that as "no AI
for this chapter" and the extraction continues without it.
"""

from __future__ import annotations

import json
import logging
import os
import time
import urllib.error
from pathlib import Path
from urllib.request import Request, urlopen
from dataclasses import dataclass

logger = logging.getLogger("doc_extractor_ai")

__all__ = [
    "AIProviderError",
    "Provider",
    "configured_providers",
    "default_provider",
    "delete_saved_key",
    "list_providers",
    "list_all_providers",
    "resolve_provider",
    "save_key",
    "saved_keys",
    "complete",
]

GEMINI_BASE = "https://generativelanguage.googleapis.com/v1beta"
OPENAI_BASE = "https://api.openai.com/v1"
DEEPSEEK_BASE = "https://api.deepseek.com/v1"

DEFAULT_MODELS = {
    "gemini": "gemini-3-flash-preview",
    "openai": "gpt-4o-mini",
    "deepseek": "deepseek-chat",
}

# Preset endpoints (base URL + transport), shared by the env-key presets
# and by a per-extraction key typed into the web panel.
PRESET_ENDPOINTS = {
    "gemini": (GEMINI_BASE, "gemini"),
    "openai": (OPENAI_BASE, "openai"),
    "deepseek": (DEEPSEEK_BASE, "openai"),
}

LABELS = {
    "gemini": "جمینای (Gemini)",
    "openai": "OpenAI",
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

    Only presets (gemini/openai/deepseek) are savable — a custom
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
    """The AI call failed (message is safe to log: never holds a key)."""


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
    for provider_id in ("gemini", "openai", "deepseek"):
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

    ``name`` is a preset id (``gemini``/``openai``/``deepseek``), ``custom``
    (needs ``custom`` = {base_url, api_key, model}, in-memory only), or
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
            message = str(detail.get("error", {}).get("message", "")) \
                or str(detail.get("error", "")) or f"HTTP {exc.code}"
        except Exception:  # noqa: BLE001 - non-JSON error body
            message = f"HTTP {exc.code}"
        raise _Retryable(message, exc.code) from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise _Retryable(f"network error: {exc}") from exc


def _is_retryable(exc: Exception) -> bool:
    if isinstance(exc, _Retryable):
        return exc.status is None or exc.status in (408, 429, 500, 502,
                                                    503, 504)
    return False


def complete(provider: Provider, system: str, user: str,
             temperature: float = 0.2, timeout: float = 120.0) -> str:
    """One chat call; returns the model's text. Retries twice on
    429/503/5xx or network errors, then raises AIProviderError."""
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
    last_exc: Exception | None = None
    for attempt in range(3):
        try:
            return parse(_post_json(url, payload, headers, timeout))
        except Exception as exc:  # noqa: BLE001 - retry policy below
            last_exc = exc
            if attempt < 2 and _is_retryable(exc):
                logger.warning("AI call failed (%s), retry %d/2",
                               provider.id, attempt + 1)
                time.sleep(RETRY_DELAYS[attempt])
                continue
            break
    logger.warning("AI call failed for provider %s: %s",
                   provider.id, last_exc)
    raise AIProviderError(str(last_exc) if last_exc else "AI call failed")

"""Tests for the multi-provider AI layer.

Keys never appear in logs or reprs; the OpenAI-compatible request shape
and the Gemini native request shape are both pinned; 503 retries twice
and then fails cleanly; no key configured -> no provider.
"""

from __future__ import annotations

import io
import json
import os
import urllib.error
from unittest.mock import patch

import pytest

from app import ai_provider
from app.ai_provider import (
    AIProviderError,
    Provider,
    complete,
    complete_with_fallback,
    configured_providers,
    default_provider,
    delete_saved_key,
    list_all_providers,
    list_providers,
    parse_providers_list,
    provider_from_spec,
    resolve_provider,
    save_key,
    saved_keys,
    short_reason,
)


def _resp(payload: dict):
    body = json.dumps(payload).encode("utf-8")

    class Resp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    return Resp(body)


def _openai_ok(text: str):
    return _resp({"choices": [{"message": {"content": text}}]})


def _gemini_ok(text: str):
    return _resp({"candidates": [{"content": {"parts": [{"text": text}]}}]})


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for key in ("GEMINI_API_KEY", "OPENAI_API_KEY", "OPENROUTER_API_KEY",
                "DEEPSEEK_API_KEY",
                "CUSTOM_AI_BASE_URL", "CUSTOM_AI_API_KEY",
                "CUSTOM_AI_MODEL", "GEMINI_MODEL", "OPENAI_MODEL",
                "OPENROUTER_MODEL", "DEEPSEEK_MODEL"):
        monkeypatch.delenv(key, raising=False)


def test_no_keys_no_providers():
    assert configured_providers() == []
    assert default_provider() is None
    assert resolve_provider(None) is None
    assert resolve_provider("gemini") is None


def test_gemini_preset_from_env(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "k-gemini")
    providers = configured_providers()
    assert [p.id for p in providers] == ["gemini"]
    p = providers[0]
    assert p.transport == "gemini"
    assert p.model == "gemini-3-flash-preview"
    assert p.base_url == "https://generativelanguage.googleapis.com/v1beta"
    assert default_provider().id == "gemini"


def test_all_presets_in_order(monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "k-ds")
    monkeypatch.setenv("OPENAI_API_KEY", "k-oai")
    monkeypatch.setenv("OPENROUTER_API_KEY", "k-or")
    monkeypatch.setenv("GEMINI_API_KEY", "k-g")
    monkeypatch.setenv("CUSTOM_AI_BASE_URL", "https://x.example/v1")
    monkeypatch.setenv("CUSTOM_AI_API_KEY", "k-c")
    monkeypatch.setenv("CUSTOM_AI_MODEL", "my-model")
    ids = [p.id for p in configured_providers()]
    assert ids == ["gemini", "openai", "openrouter", "deepseek", "custom"]
    assert default_provider().id == "gemini"


def test_custom_preset_needs_all_three(monkeypatch):
    monkeypatch.setenv("CUSTOM_AI_BASE_URL", "https://x.example/v1")
    monkeypatch.setenv("CUSTOM_AI_API_KEY", "k-c")
    assert configured_providers() == []  # no model -> no provider


def test_list_providers_always_offers_custom(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "k-g")
    listed = list_providers()
    assert listed == [{"id": "gemini", "label": "جمینای (Gemini)"},
                      {"id": "custom",
                       "label": "سفارشی — آدرس بیس + کلید + مدل"}]


def test_resolve_preset_with_per_request_key(monkeypatch):
    # no server key at all: a key typed into the panel still works
    p = resolve_provider("gemini", api_key="k-panel")
    assert p is not None and p.id == "gemini"
    assert p.transport == "gemini"
    assert p.model == "gemini-3-flash-preview"
    assert p.base_url == "https://generativelanguage.googleapis.com/v1beta"
    assert p.api_key == "k-panel"
    assert "k-panel" not in repr(p)


def test_resolve_preset_key_overrides_server_key(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "k-server")
    p = resolve_provider("gemini", api_key="k-panel")
    assert p is not None and p.api_key == "k-panel"
    # without a panel key, the server key is used
    assert resolve_provider("gemini").api_key == "k-server"


def test_list_all_providers_marks_configured(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "k-g")
    listed = list_all_providers()
    assert [p["id"] for p in listed] == ["gemini", "openai", "openrouter",
                                         "deepseek", "custom"]
    by_id = {p["id"]: p for p in listed}
    assert by_id["gemini"]["configured"] is True
    assert by_id["openai"]["configured"] is False
    assert by_id["openrouter"]["configured"] is False
    assert by_id["deepseek"]["configured"] is False
    assert by_id["custom"]["configured"] is False


def test_saved_key_round_trip(tmp_path, monkeypatch):
    monkeypatch.setenv("AI_KEYS_FILE", str(tmp_path / "keys.json"))
    assert saved_keys() == {}
    save_key("gemini", "k-saved")
    assert saved_keys() == {"gemini": "k-saved"}
    # the saved key configures the provider, no env key needed
    assert [p.id for p in configured_providers()] == ["gemini"]
    assert resolve_provider("gemini").api_key == "k-saved"
    assert list_all_providers()[0]["saved"] is True
    assert list_all_providers()[1]["saved"] is False
    # deleting removes it
    assert delete_saved_key("gemini") is True
    assert saved_keys() == {}
    assert configured_providers() == []
    assert delete_saved_key("gemini") is False


def test_env_key_beats_saved_key(tmp_path, monkeypatch):
    monkeypatch.setenv("AI_KEYS_FILE", str(tmp_path / "keys.json"))
    monkeypatch.setenv("GEMINI_API_KEY", "k-env")
    save_key("gemini", "k-saved")
    assert resolve_provider("gemini").api_key == "k-env"


def test_save_key_rejects_bad_input(tmp_path, monkeypatch):
    monkeypatch.setenv("AI_KEYS_FILE", str(tmp_path / "keys.json"))
    with pytest.raises(ValueError):
        save_key("custom", "k")  # custom is never savable
    with pytest.raises(ValueError):
        save_key("gemini", "  ")


def test_resolve_custom_needs_all_fields():
    p = resolve_provider("custom", {"base_url": "https://x/v1",
                                    "api_key": "k", "model": "m"})
    assert p is not None and p.id == "custom" and p.transport == "openai"
    assert resolve_provider("custom", {"base_url": "https://x/v1",
                                       "api_key": "k"}) is None
    assert resolve_provider("custom", None) is None


def test_key_never_in_repr_or_logs(monkeypatch, caplog):
    monkeypatch.setenv("GEMINI_API_KEY", "SECRET-KEY-123")
    p = configured_providers()[0]
    assert "SECRET-KEY-123" not in repr(p)
    assert "SECRET-KEY-123" not in str(p.__dict__.keys())
    with patch.object(ai_provider, "urlopen") as fake_open, \
            patch.object(ai_provider.time, "sleep"):
        fake_open.side_effect = urllib.error.HTTPError(
            "http://x", 500, "err", {}, io.BytesIO(b"{}"))
        with pytest.raises(AIProviderError):
            complete(p, "sys", "hi")
    assert "SECRET-KEY-123" not in caplog.text


def test_openai_request_shape(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "k-oai")
    p = configured_providers()[0]
    seen = {}

    def fake_open(request, timeout=None):
        seen["url"] = request.full_url
        seen["headers"] = dict(request.header_items())
        seen["body"] = json.loads(request.data.decode("utf-8"))
        return _openai_ok('{"ok": true}')

    with patch.object(ai_provider, "urlopen", fake_open):
        assert complete(p, "SYS", "USER") == '{"ok": true}'
    assert seen["url"] == "https://api.openai.com/v1/chat/completions"
    assert seen["headers"]["Authorization"] == "Bearer k-oai"
    assert seen["body"]["model"] == "gpt-4o-mini"
    assert seen["body"]["messages"] == [
        {"role": "system", "content": "SYS"},
        {"role": "user", "content": "USER"}]
    assert seen["body"]["temperature"] == 0.2


def test_gemini_native_request_shape(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "k-gemini")
    p = configured_providers()[0]
    seen = {}

    def fake_open(request, timeout=None):
        seen["url"] = request.full_url
        seen["body"] = json.loads(request.data.decode("utf-8"))
        return _gemini_ok('{"ok": true}')

    with patch.object(ai_provider, "urlopen", fake_open):
        assert complete(p, "SYS", "USER") == '{"ok": true}'
    assert seen["url"].startswith(
        "https://generativelanguage.googleapis.com/v1beta/"
        "models/gemini-3-flash-preview:generateContent?key=")
    assert "k-gemini" in seen["url"]  # the real key only ever goes to Google
    assert seen["body"]["generationConfig"]["temperature"] == 0.2
    assert seen["body"]["generationConfig"]["responseMimeType"] == \
        "application/json"
    assert "SYS" in seen["body"]["contents"][0]["parts"][0]["text"]
    assert "USER" in seen["body"]["contents"][0]["parts"][0]["text"]


def test_retries_503_twice_then_fails(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "k-oai")
    p = configured_providers()[0]
    calls = []

    def fake_open(request, timeout=None):
        calls.append(1)
        raise urllib.error.HTTPError(
            "http://x", 503, "overloaded", {}, io.BytesIO(b"{}"))

    with patch.object(ai_provider, "urlopen", fake_open), \
            patch.object(ai_provider.time, "sleep") as sleep:
        with pytest.raises(AIProviderError):
            complete(p, "s", "u")
    assert len(calls) == 3
    assert [c.args[0] for c in sleep.call_args_list] == [1.0, 3.0]


def test_400_does_not_retry(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "k-oai")
    p = configured_providers()[0]
    calls = []

    def fake_open(request, timeout=None):
        calls.append(1)
        raise urllib.error.HTTPError(
            "http://x", 400, "bad", {}, io.BytesIO(b'{"error": {"message": "bad key"}}'))

    with patch.object(ai_provider, "urlopen", fake_open):
        with pytest.raises(AIProviderError):
            complete(p, "s", "u")
    assert len(calls) == 1


def test_bad_payload_raises(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "k-oai")
    p = configured_providers()[0]
    with patch.object(ai_provider, "urlopen",
                      return_value=_resp({"nope": 1})):
        with pytest.raises(AIProviderError):
            complete(p, "s", "u")


# ---------------------------------------------------------------------------
# OpenRouter preset (0.15.0 AI providers)
# ---------------------------------------------------------------------------

def test_openrouter_preset_from_env(monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-test-xxxx")
    providers = configured_providers()
    assert [p.id for p in providers] == ["openrouter"]
    p = providers[0]
    assert p.transport == "openai"
    assert p.base_url == "https://openrouter.ai/api/v1"
    assert p.model == "openai/gpt-4o-mini"
    assert p.label == "OpenRouter"
    assert "sk-test-xxxx" not in repr(p)


def test_openrouter_request_headers(monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-test-xxxx")
    p = configured_providers()[0]
    seen = {}

    def fake_open(request, timeout=None):
        seen["url"] = request.full_url
        seen["headers"] = {k.lower(): v for k, v in request.header_items()}
        seen["body"] = json.loads(request.data.decode("utf-8"))
        return _openai_ok('{"ok": true}')

    with patch.object(ai_provider, "urlopen", fake_open):
        assert complete(p, "SYS", "USER") == '{"ok": true}'
    assert seen["url"] == "https://openrouter.ai/api/v1/chat/completions"
    assert seen["headers"]["authorization"] == "Bearer sk-test-xxxx"
    assert seen["headers"]["http-referer"] == "https://azmoonyar.bcshopir.ir"
    assert seen["headers"]["x-title"] == "Azmoonyar"
    assert seen["body"]["model"] == "openai/gpt-4o-mini"


def test_openrouter_headers_for_base_url_match(monkeypatch):
    """A provider built from a spec with the OpenRouter base (any id)
    still gets the attribution headers."""
    p = provider_from_spec({"id": "or-1", "type": "openrouter",
                            "api_key": "sk-test-xxxx",
                            "model": "openai/gpt-4o-mini"})
    assert p is not None and p.base_url == "https://openrouter.ai/api/v1"
    seen = {}

    def fake_open(request, timeout=None):
        seen["headers"] = {k.lower(): v for k, v in request.header_items()}
        return _openai_ok('{"ok": true}')

    with patch.object(ai_provider, "urlopen", fake_open):
        complete(p, "s", "u")
    assert seen["headers"]["http-referer"] == "https://azmoonyar.bcshopir.ir"
    assert seen["headers"]["x-title"] == "Azmoonyar"


def test_openai_has_no_openrouter_headers(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-xxxx")
    p = configured_providers()[0]
    seen = {}

    def fake_open(request, timeout=None):
        seen["headers"] = {k.lower(): v for k, v in request.header_items()}
        return _openai_ok('{"ok": true}')

    with patch.object(ai_provider, "urlopen", fake_open):
        complete(p, "s", "u")
    assert "http-referer" not in seen["headers"]
    assert "x-title" not in seen["headers"]


def test_quota_429_fails_fast_without_retry(monkeypatch):
    """A 429 that mentions quota is NOT retried (a per-day quota will
    not recover in 1-3s)."""
    monkeypatch.setenv("GEMINI_API_KEY", "sk-test-xxxx")
    p = configured_providers()[0]
    calls = []

    def fake_open(request, timeout=None):
        calls.append(1)
        raise urllib.error.HTTPError(
            "http://x", 429, "too many", {},
            io.BytesIO(b'{"error": {"message": "Quota exceeded for quota metric"}}'))

    with patch.object(ai_provider, "urlopen", fake_open), \
            patch.object(ai_provider.time, "sleep") as sleep:
        with pytest.raises(AIProviderError):
            complete(p, "s", "u")
    assert len(calls) == 1
    assert sleep.call_count == 0


def test_non_quota_429_fails_fast_without_retry(monkeypatch):
    """ANY 429 fails fast with no retry — even one whose message never
    mentions quota (e.g. a plain "Rate limit exceeded"). The old code
    only failed fast on the word "quota", so a dead quota whose error
    body carried no such word retried twice per call and, across a
    whole job, wasted minutes."""
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-xxxx")
    p = configured_providers()[0]
    calls = []

    def fake_open(request, timeout=None):
        calls.append(1)
        raise urllib.error.HTTPError(
            "http://x", 429, "too many", {},
            io.BytesIO(b'{"error": {"message": "Rate limit exceeded, try again"}}'))

    with patch.object(ai_provider, "urlopen", fake_open), \
            patch.object(ai_provider.time, "sleep") as sleep:
        with pytest.raises(AIProviderError):
            complete(p, "s", "u")
    assert len(calls) == 1
    assert sleep.call_count == 0


def test_429_with_string_error_body_fails_fast(monkeypatch):
    """A 429 whose error body is a bare string (``{"error": "..."}``)
    used to degrade to the message "HTTP 429" — no "quota" word — and
    retried twice. The status code is the signal now, so it fails
    fast and the real reason survives in the error."""
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-xxxx")
    p = configured_providers()[0]
    calls = []

    def fake_open(request, timeout=None):
        calls.append(1)
        raise urllib.error.HTTPError(
            "http://x", 429, "too many", {},
            io.BytesIO(b'{"error": "Quota exceeded for this API"}'))

    with patch.object(ai_provider, "urlopen", fake_open), \
            patch.object(ai_provider.time, "sleep") as sleep:
        with pytest.raises(AIProviderError) as excinfo:
            complete(p, "s", "u")
    assert len(calls) == 1
    assert sleep.call_count == 0
    assert "Quota exceeded" in str(excinfo.value)


def test_429_fails_fast_in_fallback_without_per_provider_retry(monkeypatch):
    """In the fallback path a 429 on one provider moves to the next
    provider immediately — one call per provider, no retry sleeps."""
    providers = [_fake_provider("gemini"), _fake_provider("openrouter")]
    calls = []

    def fake_open(request, timeout=None):
        calls.append(request.full_url)
        raise urllib.error.HTTPError(
            "http://x", 429, "too many", {},
            io.BytesIO(b'{"error": {"message": "Rate limit exceeded"}}'))

    with patch.object(ai_provider, "urlopen", fake_open), \
            patch.object(ai_provider.time, "sleep") as sleep:
        with pytest.raises(AIProviderError) as excinfo:
            complete_with_fallback(providers, "s", "u")
    assert excinfo.value.all_failed is True
    assert len(calls) == 2  # one per provider, no retries
    assert sleep.call_count == 0


# ---------------------------------------------------------------------------
# provider_from_spec / parse_providers_list
# ---------------------------------------------------------------------------

def test_provider_from_spec_presets():
    p = provider_from_spec({"id": "gemini", "type": "gemini",
                            "api_key": "sk-test-xxxx",
                            "model": "gemini-3-flash-preview"})
    assert p is not None and p.id == "gemini"
    assert p.transport == "gemini"
    assert p.base_url == "https://generativelanguage.googleapis.com/v1beta"

    p = provider_from_spec({"id": "openrouter", "type": "openrouter",
                            "api_key": "sk-test-xxxx",
                            "model": "openai/gpt-4o-mini"})
    assert p is not None and p.transport == "openai"
    assert p.base_url == "https://openrouter.ai/api/v1"

    # a supplied base_url wins over the preset base
    p = provider_from_spec({"id": "deepseek", "type": "deepseek",
                            "api_key": "sk-test-xxxx",
                            "base_url": "https://proxy.example/v1",
                            "model": "deepseek-chat"})
    assert p is not None and p.base_url == "https://proxy.example/v1"


def test_provider_from_spec_custom_and_rejects():
    p = provider_from_spec({"id": "c1", "type": "custom",
                            "api_key": "sk-test-xxxx",
                            "base_url": "https://x.example/v1",
                            "model": "m"})
    assert p is not None and p.id == "c1" and p.transport == "openai"
    # custom without a base_url is unusable
    assert provider_from_spec({"id": "c1", "type": "custom",
                               "api_key": "sk-test-xxxx",
                               "model": "m"}) is None
    # missing key / model -> None
    assert provider_from_spec({"id": "g", "type": "gemini",
                               "model": "m"}) is None
    assert provider_from_spec({"id": "g", "type": "gemini",
                               "api_key": "sk-test-xxxx"}) is None
    # unknown type -> None
    assert provider_from_spec({"id": "x", "type": "anthropic",
                               "api_key": "sk-test-xxxx",
                               "model": "m"}) is None
    assert provider_from_spec(None) is None
    assert provider_from_spec("not-a-dict") is None


def test_parse_providers_list_valid():
    raw = json.dumps([
        {"id": "gemini", "type": "gemini", "api_key": "sk-test-1",
         "model": "gemini-3-flash-preview"},
        {"id": "openrouter", "type": "openrouter", "api_key": "sk-test-2",
         "model": "openai/gpt-4o-mini"},
        {"id": "c1", "type": "custom", "api_key": "sk-test-3",
         "base_url": "https://x.example/v1", "model": "m"},
    ])
    providers = parse_providers_list(raw)
    assert [p.id for p in providers] == ["gemini", "openrouter", "c1"]
    assert providers[0].transport == "gemini"
    assert providers[1].base_url == "https://openrouter.ai/api/v1"
    assert providers[2].base_url == "https://x.example/v1"
    # an already-decoded list works too
    assert [p.id for p in parse_providers_list(json.loads(raw))] == \
        ["gemini", "openrouter", "c1"]


def test_parse_providers_list_bad_input():
    assert parse_providers_list("not json{{") == []
    assert parse_providers_list("") == []
    assert parse_providers_list(None) == []
    assert parse_providers_list('{"id": "gemini"}') == []  # not a list
    assert parse_providers_list(42) == []
    # entries missing key/model are skipped, the good one survives
    raw = json.dumps([
        {"id": "bad", "type": "gemini", "model": "m"},
        {"id": "bad2", "type": "openai", "api_key": "sk-test-2"},
        {"id": "nope", "type": "unknown", "api_key": "sk-test-3",
         "model": "m"},
        "not-a-dict",
        {"id": "good", "type": "openai", "api_key": "sk-test-4",
         "model": "gpt-4o-mini"},
    ])
    assert [p.id for p in parse_providers_list(raw)] == ["good"]


def test_short_reason_quota_and_key():
    assert short_reason("Quota exceeded for quota metric") == \
        "سهمیه تمام شده است"
    assert short_reason("API key not valid. Please pass a valid API key.") == \
        "کلید نامعتبر است"
    assert short_reason("network error: boom") == \
        "اتصال به ارائه‌دهنده برقرار نشد"
    assert "boom" in short_reason("some other failure: boom")


# ---------------------------------------------------------------------------
# complete_with_fallback
# ---------------------------------------------------------------------------

def _fake_provider(pid, transport="openai"):
    return Provider(id=pid, label=pid, transport=transport,
                    base_url="https://x.example/v1",
                    api_key="sk-test-xxxx", model="m")


def test_fallback_tries_next_on_429(monkeypatch):
    providers = [_fake_provider("gemini"), _fake_provider("openrouter")]
    calls = []

    def fake_complete(provider, system, user, temperature=0.2, timeout=120.0):
        calls.append(provider.id)
        if provider.id == "gemini":
            raise AIProviderError("Quota exceeded for quota metric")
        return '{"ok": true}'

    with patch.object(ai_provider, "complete", fake_complete):
        text, used = complete_with_fallback(providers, "s", "u")
    assert text == '{"ok": true}'
    assert used == "openrouter"
    assert calls == ["gemini", "openrouter"]


def test_fallback_first_success_wins(monkeypatch):
    providers = [_fake_provider("gemini"), _fake_provider("openrouter")]
    with patch.object(ai_provider, "complete",
                      return_value="first") as fake:
        text, used = complete_with_fallback(providers, "s", "u")
    assert (text, used) == ("first", "gemini")
    assert fake.call_count == 1


def test_fallback_all_fail_names_every_provider():
    providers = [_fake_provider("gemini"),
                 _fake_provider("openrouter"),
                 _fake_provider("deepseek")]

    def fake_complete(provider, system, user, temperature=0.2, timeout=120.0):
        raise AIProviderError("Quota exceeded for quota metric")

    with patch.object(ai_provider, "complete", fake_complete):
        with pytest.raises(AIProviderError) as excinfo:
            complete_with_fallback(providers, "s", "u")
    msg = str(excinfo.value)
    assert excinfo.value.all_failed is True
    assert "gemini" in msg and "openrouter" in msg and "deepseek" in msg
    assert "سهمیه" in msg
    assert "sk-test-xxxx" not in msg


def test_fallback_all_fail_mixed_reasons():
    providers = [_fake_provider("gemini"), _fake_provider("openrouter")]

    def fake_complete(provider, system, user, temperature=0.2, timeout=120.0):
        if provider.id == "gemini":
            raise AIProviderError("Quota exceeded")
        raise AIProviderError("network error: down")

    with patch.object(ai_provider, "complete", fake_complete):
        with pytest.raises(AIProviderError) as excinfo:
            complete_with_fallback(providers, "s", "u")
    msg = str(excinfo.value)
    assert "gemini" in msg and "openrouter" in msg
    assert "سهمیه" in msg  # the gemini reason survives per-provider


def test_fallback_empty_list_raises():
    with pytest.raises(AIProviderError):
        complete_with_fallback([], "s", "u")

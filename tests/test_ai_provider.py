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
    configured_providers,
    default_provider,
    delete_saved_key,
    list_all_providers,
    list_providers,
    resolve_provider,
    save_key,
    saved_keys,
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
    for key in ("GEMINI_API_KEY", "OPENAI_API_KEY", "DEEPSEEK_API_KEY",
                "CUSTOM_AI_BASE_URL", "CUSTOM_AI_API_KEY",
                "CUSTOM_AI_MODEL", "GEMINI_MODEL", "OPENAI_MODEL",
                "DEEPSEEK_MODEL"):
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
    monkeypatch.setenv("GEMINI_API_KEY", "k-g")
    monkeypatch.setenv("CUSTOM_AI_BASE_URL", "https://x.example/v1")
    monkeypatch.setenv("CUSTOM_AI_API_KEY", "k-c")
    monkeypatch.setenv("CUSTOM_AI_MODEL", "my-model")
    ids = [p.id for p in configured_providers()]
    assert ids == ["gemini", "openai", "deepseek", "custom"]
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
    assert [p["id"] for p in listed] == ["gemini", "openai", "deepseek",
                                         "custom"]
    by_id = {p["id"]: p for p in listed}
    assert by_id["gemini"]["configured"] is True
    assert by_id["openai"]["configured"] is False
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

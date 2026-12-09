"""API tests for the interactive layer wiring: provider listing,
per-job AI options, the no-key fallback, and the custom-key rule
(a one-off custom key is never written to disk)."""

from __future__ import annotations

import io
import json
import time
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import app.main as main_mod
from app.main import app

TEXT = ("نقشه یعنی تصویر کوچک‌شده از یک جا است.\n"
        "راهنمای نقشه معنای رنگ‌ها را می‌گوید.\n")


@pytest.fixture()
def isolated_jobs(tmp_path, monkeypatch):
    jobs_dir = tmp_path / "jobs"
    jobs_dir.mkdir()
    monkeypatch.setattr(main_mod, "JOBS_DIR", jobs_dir)
    monkeypatch.setattr(main_mod, "BASE_DIR", tmp_path)
    yield jobs_dir
    main_mod.jobs.clear()


def _upload_and_wait(client, data=None, timeout=120):
    files = {"file": ("book.txt", io.BytesIO(TEXT.encode("utf-8")),
                      "text/plain")}
    r = client.post("/api/extract", files=files, data=data or {})
    assert r.status_code == 200, r.text
    job_id = r.json()["job_id"]
    deadline = time.time() + timeout
    while time.time() < deadline:
        s = client.get(f"/api/jobs/{job_id}").json()
        if s["status"] == "done":
            return job_id
        if s["status"] == "error":
            raise AssertionError(f"job failed: {s}")
        time.sleep(0.5)
    raise AssertionError("job timed out")


def test_ai_providers_lists_configured_only(monkeypatch, isolated_jobs):
    monkeypatch.setenv("GEMINI_API_KEY", "key-one")
    monkeypatch.setenv("OPENAI_API_KEY", "key-two")
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    with TestClient(app) as client:
        r = client.get("/api/ai-providers")
    assert r.status_code == 200, r.text
    body = r.json()
    ids = [p["id"] for p in body["providers"]]
    assert "gemini" in ids and "openai" in ids
    assert "deepseek" not in ids
    assert "custom" in ids  # always offered for a one-off key
    assert body["default"] == "gemini"
    assert body["configured"] == ["gemini", "openai"]
    # keys are never exposed
    assert "key-one" not in r.text and "key-two" not in r.text


def test_ai_providers_empty_when_no_key(monkeypatch, isolated_jobs):
    for var in ("GEMINI_API_KEY", "OPENAI_API_KEY", "DEEPSEEK_API_KEY",
                "CUSTOM_AI_BASE_URL", "CUSTOM_AI_API_KEY",
                "CUSTOM_AI_MODEL"):
        monkeypatch.delenv(var, raising=False)
    with TestClient(app) as client:
        r = client.get("/api/ai-providers")
    body = r.json()
    assert [p["id"] for p in body["providers"]] == ["custom"]
    assert body["default"] is None
    assert body["configured"] == []


def test_no_key_fallback_is_plain(isolated_jobs, monkeypatch):
    """No provider configured -> extraction still works and book.html
    is exactly the plain render (golden rule)."""
    for var in ("GEMINI_API_KEY", "OPENAI_API_KEY", "DEEPSEEK_API_KEY"):
        monkeypatch.delenv(var, raising=False)
    with TestClient(app) as client:
        job_id = _upload_and_wait(client)
        s = client.get(f"/api/jobs/{job_id}").json()
        assert s["status"] == "done"
        assert s["ai"] is None and s["translation"] is None
        book = client.get(f"/api/jobs/{job_id}/book.html").text
        assert "concepts-data" not in book
        assert "book-translated" not in book
        # translated.txt does not exist without a translation
        assert client.get(f"/api/jobs/{job_id}/translated.txt").status_code == 404


def test_interactive_wiring_with_fake_provider(isolated_jobs, monkeypatch):
    """With a configured provider the job generates concepts + a
    translation, book.html carries them, and the ZIP has translated.txt."""
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")

    def fake_concepts(provider, result, chapters, **kwargs):
        assert provider.id == "gemini"
        return {"concepts": {
                    "c1": {"term": "نقشه", "page": 1,
                           "explanation": "نقشه یک تصویر کوچک‌شده است.",
                           "example": "در خانه نقشهٔ اتاق را می‌کشیم.",
                           "related": [], "chapter": chapters[0]["title"]}},
                "by_chapter": [{"title": chapters[0]["title"],
                                "start_page": chapters[0]["start_page"],
                                "concept_ids": ["c1"]}]}

    def fake_translate(provider, result, chapters, target_lang, **kwargs):
        assert target_lang == "fa"
        return {"lang": "fa", "pages": {1: "ترجمهٔ آزمایشی صفحهٔ یک."}}

    monkeypatch.setattr(main_mod, "generate_concepts", fake_concepts)
    monkeypatch.setattr(main_mod, "translate_book", fake_translate)
    with TestClient(app) as client:
        job_id = _upload_and_wait(
            client, data={"ai_provider": "gemini", "translate": "true",
                          "translate_lang": "fa"})
        s = client.get(f"/api/jobs/{job_id}").json()
        assert s["ai"]["concepts"] == 1
        assert s["ai"]["provider"] == "gemini"
        assert s["translation"]["available"] is True
        assert s["translation"]["lang"] == "fa"
        book = client.get(f"/api/jobs/{job_id}/book.html").text
        assert 'data-concept="c1"' in book
        assert "book-translated" in book
        assert "ترجمهٔ آزمایشی صفحهٔ یک." in book
        tr = client.get(f"/api/jobs/{job_id}/translated.txt")
        assert tr.status_code == 200
        assert "ترجمهٔ آزمایشی صفحهٔ یک." in tr.text
        z = client.get(f"/api/jobs/{job_id}/download")
        names = zipfile.ZipFile(io.BytesIO(z.content)).namelist()
        assert "translated.txt" in names
        assert "book.html" in names


def test_custom_key_is_never_stored(isolated_jobs, monkeypatch):
    """A custom key supplied for one extraction is used in-memory only:
    it must not appear in job.json, the job status, or any job file."""
    secret = "sk-custom-SECRET-VALUE-12345"
    calls = []

    def fake_concepts(provider, result, chapters, **kwargs):
        calls.append(provider)
        return {"concepts": {}, "by_chapter": []}

    monkeypatch.setattr(main_mod, "generate_concepts", fake_concepts)
    with TestClient(app) as client:
        job_id = _upload_and_wait(client, data={
            "ai_provider": "custom",
            "ai_custom_base_url": "https://example.invalid/v1",
            "ai_custom_api_key": secret,
            "ai_custom_model": "test-model"})
        s = client.get(f"/api/jobs/{job_id}").json()
        assert s["status"] == "done"
        assert secret not in json.dumps(s, ensure_ascii=False)
        job_json = (isolated_jobs / job_id / "job.json").read_text(
            encoding="utf-8")
        assert secret not in job_json
        assert "sk-custom" not in job_json
        for path in (isolated_jobs / job_id).rglob("*"):
            if path.is_file() and path.name != "input.txt":
                assert secret.encode() not in path.read_bytes(), path
    # the custom provider really was the one used for the job
    assert calls and calls[0].id == "custom"
    assert calls[0].model == "test-model"


def test_preset_key_is_never_stored(isolated_jobs, monkeypatch):
    """A preset key typed into the panel for one extraction is used
    in-memory only: it must not appear in job.json, the job status,
    or any job file."""
    secret = "sk-panel-gemini-123"
    calls = []

    def fake_concepts(provider, result, chapters, **kwargs):
        calls.append(provider)
        return {"concepts": {}, "by_chapter": []}

    monkeypatch.setattr(main_mod, "generate_concepts", fake_concepts)
    with TestClient(app) as client:
        job_id = _upload_and_wait(client, data={
            "ai_provider": "gemini",
            "ai_api_key": secret})
        s = client.get(f"/api/jobs/{job_id}").json()
        assert s["status"] == "done"
        assert secret not in json.dumps(s, ensure_ascii=False)
        job_json = (isolated_jobs / job_id / "job.json").read_text(
            encoding="utf-8")
        assert secret not in job_json
        assert "sk-panel" not in job_json
        for path in (isolated_jobs / job_id).rglob("*"):
            if path.is_file() and path.name != "input.txt":
                assert secret.encode() not in path.read_bytes(), path
    # the panel key really was the one used for the job
    assert calls and calls[0].id == "gemini"
    assert calls[0].api_key == secret
    assert calls[0].model == "gemini-3-flash-preview"


def test_ai_providers_lists_all_presets(monkeypatch, isolated_jobs):
    for var in ("GEMINI_API_KEY", "OPENAI_API_KEY", "DEEPSEEK_API_KEY",
                "CUSTOM_AI_BASE_URL", "CUSTOM_AI_API_KEY",
                "CUSTOM_AI_MODEL"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("GEMINI_API_KEY", "key-one")
    with TestClient(app) as client:
        r = client.get("/api/ai-providers")
    body = r.json()
    # the bot still sees configured-only
    assert [p["id"] for p in body["providers"]] == ["gemini", "custom"]
    # the panel sees every preset, with its configured flag
    by_id = {p["id"]: p for p in body["all_providers"]}
    assert [p["id"] for p in body["all_providers"]] == [
        "gemini", "openai", "openrouter", "deepseek", "custom"]
    assert by_id["gemini"]["configured"] is True
    assert by_id["openai"]["configured"] is False
    assert by_id["openrouter"]["configured"] is False
    assert by_id["deepseek"]["configured"] is False
    assert by_id["custom"]["configured"] is False
    assert body["default"] == "gemini"
    assert "key-one" not in r.text


def test_save_ai_key_endpoint(tmp_path, monkeypatch, isolated_jobs):
    monkeypatch.setenv("AI_KEYS_FILE", str(tmp_path / "keys.json"))
    for var in ("GEMINI_API_KEY", "OPENAI_API_KEY", "DEEPSEEK_API_KEY"):
        monkeypatch.delenv(var, raising=False)
    with TestClient(app) as client:
        r = client.post("/api/ai-keys", json={
            "provider": "gemini", "api_key": "sk-saved-123"})
        assert r.status_code == 200, r.text
        assert r.json() == {"provider": "gemini", "saved": True}
        # the key is never echoed back anywhere
        assert "sk-saved-123" not in r.text
        body = client.get("/api/ai-providers").json()
        by_id = {p["id"]: p for p in body["all_providers"]}
        assert by_id["gemini"]["configured"] is True
        assert by_id["gemini"]["saved"] is True
        assert "sk-saved-123" not in json.dumps(body)
        assert body["providers"][0]["id"] == "gemini"  # bot sees it too
        # delete it again
        r = client.delete("/api/ai-keys/gemini")
        assert r.json() == {"provider": "gemini", "deleted": True}
        body = client.get("/api/ai-providers").json()
        by_id = {p["id"]: p for p in body["all_providers"]}
        assert by_id["gemini"]["configured"] is False
        assert by_id["gemini"]["saved"] is False
        r = client.delete("/api/ai-keys/gemini")
        assert r.json()["deleted"] is False


def test_save_ai_key_rejects_bad_provider(tmp_path, monkeypatch,
                                         isolated_jobs):
    monkeypatch.setenv("AI_KEYS_FILE", str(tmp_path / "keys.json"))
    with TestClient(app) as client:
        r = client.post("/api/ai-keys", json={
            "provider": "custom", "api_key": "k"})
        assert r.status_code == 400
        r = client.post("/api/ai-keys", json={
            "provider": "gemini", "api_key": ""})
        assert r.status_code == 400


def test_generation_failure_never_fails_extraction(isolated_jobs,
                                                   monkeypatch):
    """A provider that blows up mid-generation still leaves a complete
    plain extraction behind — and both AI endpoints fail VISIBLY (503
    with the recorded reason) instead of silently producing nothing."""
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")

    def boom(*args, **kwargs):
        raise RuntimeError("provider down")

    monkeypatch.setattr(main_mod, "generate_concepts", boom)
    monkeypatch.setattr(main_mod, "generate_key_points", boom)
    with TestClient(app) as client:
        job_id = _upload_and_wait(client)
        s = client.get(f"/api/jobs/{job_id}").json()
        assert s["status"] == "done"
        assert s["ai"] is None
        book = client.get(f"/api/jobs/{job_id}/book.html").text
        assert "concepts-data" not in book
        assert "نقشه" in book
        for path in ("concepts", "keypoints"):
            r = client.get(f"/api/jobs/{job_id}/{path}")
            assert r.status_code == 503, r.text
            assert "failed" in r.json()["detail"]


def test_keypoints_endpoint_with_fake_provider(isolated_jobs, monkeypatch):
    """With a configured provider the job generates key points, the
    /keypoints endpoint serves them, and ai_status records ok."""
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")

    def fake_concepts(provider, result, chapters, **kwargs):
        return {"concepts": {}, "by_chapter": []}

    def fake_key_points(provider, result, chapters, **kwargs):
        return {"chapters": [{
            "chapter": chapters[0]["title"],
            "start_page": chapters[0]["start_page"],
            "end_page": chapters[0]["end_page"],
            "points": ["نقشه یعنی تصویر کوچک‌شده از یک جا است."],
            "important_sentences": [
                {"sentence": "نقشه یعنی تصویر کوچک‌شده از یک جا است.",
                 "page": 1}],
        }]}

    monkeypatch.setattr(main_mod, "generate_concepts", fake_concepts)
    monkeypatch.setattr(main_mod, "generate_key_points", fake_key_points)
    with TestClient(app) as client:
        job_id = _upload_and_wait(client, data={"ai_provider": "gemini"})
        s = client.get(f"/api/jobs/{job_id}").json()
        assert s["status"] == "done"
        assert s["ai"]["key_points"] == 1
        kp = client.get(f"/api/jobs/{job_id}/keypoints")
        assert kp.status_code == 200, kp.text
        assert kp.json()["chapters"][0]["points"] == [
            "نقشه یعنی تصویر کوچک‌شده از یک جا است."]
        assert kp.json()["chapters"][0]["important_sentences"][0]["page"] == 1
        result = client.get(f"/api/jobs/{job_id}/result").json()
        assert result["ai_status"]["key_points"] == "ok"
        assert result["ai_status"]["concepts"] == (
            "empty: the model produced no valid concepts")


def test_keypoints_endpoint_no_key_is_503_visible(isolated_jobs, monkeypatch):
    """No provider configured -> extraction still works and stays
    plain, but the AI endpoints fail VISIBLY (503 with the reason),
    never silently."""
    for var in ("GEMINI_API_KEY", "OPENAI_API_KEY", "DEEPSEEK_API_KEY"):
        monkeypatch.delenv(var, raising=False)
    with TestClient(app) as client:
        job_id = _upload_and_wait(client)
        s = client.get(f"/api/jobs/{job_id}").json()
        assert s["status"] == "done"
        assert s["ai"] is None
        for path in ("concepts", "keypoints"):
            r = client.get(f"/api/jobs/{job_id}/{path}")
            assert r.status_code == 503, r.text
            assert "no AI provider" in r.json()["detail"]
        # A job that never existed is still a plain 404.
        assert client.get("/api/jobs/nope/keypoints").status_code == 404
        assert client.get("/api/jobs/nope/concepts").status_code == 404


def test_job_status_includes_created_at(isolated_jobs, monkeypatch):
    """The job status carries created_at (epoch seconds) so the Mini
    App can bound a long-running conversion (stale after 15 min)
    instead of polling forever."""
    with TestClient(app) as client:
        job_id = _upload_and_wait(client)
        s = client.get(f"/api/jobs/{job_id}").json()
        assert isinstance(s.get("created_at"), (int, float))
        assert s["created_at"] > 0


def test_interactive_phase_bounded_by_budget(isolated_jobs, monkeypatch):
    """A slow provider cannot hold the job in processing forever: with
    a tiny budget the extraction still finishes (done) with whatever
    the AI produced so far, and the book files exist. Regression test
    for the tourism refresh, whose 22 free-model calls took ~8 min
    with progress stuck at 0.0 and no bound at all."""
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.setattr(main_mod, "INTERACTIVE_AI_BUDGET_SECONDS", 0.6)

    def slow_concepts(provider, result, chapters, **kwargs):
        time.sleep(0.5)
        return {"concepts": {}, "by_chapter": []}

    def slow_key_points(provider, result, chapters, **kwargs):
        time.sleep(0.5)
        return {"chapters": []}

    monkeypatch.setattr(main_mod, "generate_concepts", slow_concepts)
    monkeypatch.setattr(main_mod, "generate_key_points", slow_key_points)
    t0 = time.time()
    with TestClient(app) as client:
        job_id = _upload_and_wait(client, data={"ai_provider": "gemini"},
                                  timeout=60)
        elapsed = time.time() - t0
        s = client.get(f"/api/jobs/{job_id}").json()
        assert s["status"] == "done"
        assert elapsed < 30
        assert (isolated_jobs / job_id / "book.html").exists()
        assert (isolated_jobs / job_id / "extracted.json").exists()

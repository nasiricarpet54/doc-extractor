"""Telegram delivery tests: web/API extractions send their outputs to
the user's Telegram chat (send-only — the web service never polls).

The Bot API HTTP layer is mocked: telegram_delivery._http_post is
replaced with a recorder, so no real Telegram call is ever made.
"""

from __future__ import annotations

import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import app.main as main_mod
import app.telegram_delivery as delivery
from app.main import UrlRequest, app
from tests.make_samples import SAMPLES


class _FakeResp:
    def __init__(self, ok: bool = True):
        self._ok = ok

    def json(self):
        return {"ok": self._ok}


class _Recorder:
    """Records every mocked Bot API call: (method, data, files)."""

    def __init__(self, ok: bool = True, fail_with: Exception | None = None):
        self.calls: list[tuple[str, dict, dict | None]] = []
        self.ok = ok
        self.fail_with = fail_with

    def __call__(self, url, data=None, files=None, timeout=None):
        if self.fail_with is not None:
            raise self.fail_with
        method = url.rsplit("/", 1)[-1]
        self.calls.append((method, dict(data or {}), files))
        return _FakeResp(self.ok)

    def documents(self):
        """Filenames sent via sendDocument, in order."""
        out = []
        for method, _data, files in self.calls:
            if method == "sendDocument":
                out.append(files["document"][0])
        return out

    def messages(self):
        return [d.get("text", "") for m, d, _f in self.calls
                if m == "sendMessage"]


@pytest.fixture()
def env_on(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "test-token")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "123456789")


@pytest.fixture()
def job_dir(tmp_path):
    d = tmp_path / "job"
    d.mkdir()
    for name, text in {
        "full.txt": "full text",
        "document.md": "# md",
        "book.html": "<html></html>",
        "extracted.json": "{}",
        "document.docx": "PK\x03\x04",
        "output.zip": "PK\x03\x04",
        "translated.txt": "translated",
        "exam-bundle.zip": "PK\x03\x04",
    }.items():
        (d / name).write_text(text, encoding="utf-8")
    return d


def _job(exam_ready=True, save=True):
    return {"save_to_exam": save,
            "exam": {"status": "ready" if exam_ready else "error",
                     "chapters": 7, "images": 568}}


def test_telegram_configured(env_on):
    assert delivery.telegram_configured() is True


def test_telegram_not_configured(monkeypatch):
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)
    assert delivery.telegram_configured() is False


def test_not_configured_sends_nothing(monkeypatch, job_dir):
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)
    rec = _Recorder()
    monkeypatch.setattr(delivery, "_http_post", rec)
    out = delivery.deliver_job_outputs(job_dir, "abc123", "C405.pdf",
                                       _job())
    assert out["reason"] == "not_configured"
    assert out["delivered"] is False
    assert rec.calls == []


def test_delivers_full_file_set(env_on, monkeypatch, job_dir):
    rec = _Recorder()
    monkeypatch.setattr(delivery, "_http_post", rec)
    out = delivery.deliver_job_outputs(job_dir, "abc123", "C405.pdf",
                                       _job())
    assert out["delivered"] is True
    assert out["failed"] == []
    assert rec.documents() == [
        "C405-extracted.txt", "C405-extracted.md", "C405-book.html",
        "C405-extracted.json", "C405.docx", "C405-extracted.zip",
        "C405-translated.txt", "C405-exam-bundle.zip",
    ]
    assert rec.messages()[0].startswith("استخراج «C405.pdf» تمام شد")
    assert "۷ فصل" in rec.messages()[1] or "7 فصل" in rec.messages()[1]


def test_exam_bundle_skipped_when_not_ready(env_on, monkeypatch, job_dir):
    rec = _Recorder()
    monkeypatch.setattr(delivery, "_http_post", rec)
    out = delivery.deliver_job_outputs(job_dir, "abc123", "C405.pdf",
                                       _job(exam_ready=False))
    assert "C405-exam-bundle.zip" not in rec.documents()
    assert out["delivered"] is True

    rec2 = _Recorder()
    monkeypatch.setattr(delivery, "_http_post", rec2)
    delivery.deliver_job_outputs(job_dir, "abc123", "C405.pdf",
                                 _job(save=False))
    assert "C405-exam-bundle.zip" not in rec2.documents()


def test_big_file_falls_back_to_link(env_on, monkeypatch, job_dir):
    # shrink the cap so small files trip it (no 51 MB fixture needed)
    monkeypatch.setattr(delivery, "TELEGRAM_SEND_LIMIT", 1)
    rec = _Recorder()
    monkeypatch.setattr(delivery, "_http_post", rec)
    out = delivery.deliver_job_outputs(job_dir, "abc123", "C405.pdf",
                                       _job())
    assert rec.documents() == []  # nothing sent as a document
    assert out["linked"], "oversized files must fall back to links"
    link_msgs = [m for m in rec.messages() if "۵۰ مگابایت" in m]
    assert len(link_msgs) == len(out["linked"])
    assert all("/api/jobs/abc123/" in m for m in link_msgs)


def test_failed_send_never_raises(env_on, monkeypatch, job_dir):
    rec = _Recorder(fail_with=RuntimeError("network down"))
    monkeypatch.setattr(delivery, "_http_post", rec)
    out = delivery.deliver_job_outputs(job_dir, "abc123", "C405.pdf",
                                       _job())
    assert out["delivered"] is False
    assert out["reason"] == "all_failed"

    rec2 = _Recorder(ok=False)  # Telegram answered {"ok": false}
    monkeypatch.setattr(delivery, "_http_post", rec2)
    out2 = delivery.deliver_job_outputs(job_dir, "abc123", "C405.pdf",
                                        _job())
    assert out2["delivered"] is False


def test_no_polling_imports():
    """The web service must stay send-only: no python-telegram-bot
    polling (a second poller is the phantom-instance bug)."""
    main_src = (Path(__file__).resolve().parent.parent
                / "app" / "main.py").read_text(encoding="utf-8")
    assert "from telegram import" not in main_src
    assert "run_polling" not in main_src
    assert "Updater" not in main_src
    assert "telegram_delivery" in main_src
    dl_src = (Path(__file__).resolve().parent.parent
              / "app" / "telegram_delivery.py").read_text(encoding="utf-8")
    assert "from telegram import" not in dl_src
    assert "run_polling" not in dl_src
    assert "python-telegram-bot" not in dl_src


def test_telegram_status_endpoint(monkeypatch):
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)
    with TestClient(app) as client:
        assert client.get("/api/telegram-status").json() == {
            "configured": False}
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "tok")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "123")
    with TestClient(app) as client:
        assert client.get("/api/telegram-status").json() == {
            "configured": True}


def test_url_request_defaults_send_to_telegram():
    assert UrlRequest(url="https://example.com/x.pdf").send_to_telegram is True
    assert UrlRequest(url="https://example.com/x.pdf",
                      send_to_telegram=False).send_to_telegram is False


@pytest.fixture()
def isolated_jobs(tmp_path, monkeypatch):
    jobs_dir = tmp_path / "jobs"
    jobs_dir.mkdir()
    monkeypatch.setattr(main_mod, "JOBS_DIR", jobs_dir)
    monkeypatch.setattr(main_mod, "BASE_DIR", tmp_path)
    yield jobs_dir
    main_mod.jobs.clear()


def test_extract_stores_send_to_telegram_flag(isolated_jobs, monkeypatch):
    """The panel's checkbox reaches the job: explicit false is stored,
    and omitting it defaults to true (checkbox default: checked)."""
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)
    with TestClient(app) as client:
        with open(SAMPLES / "sample_fa.pdf", "rb") as fh:
            r = client.post("/api/extract",
                            files={"file": ("sample_fa.pdf", fh)},
                            data={"interactive": "false",
                                  "send_to_telegram": "false"})
        assert r.status_code == 200, r.text
        job_id = r.json()["job_id"]
        assert main_mod.jobs[job_id]["send_to_telegram"] is False
        # wait for the (delivery-free) job to finish, then check done
        deadline = time.time() + 120
        while time.time() < deadline:
            s = client.get(f"/api/jobs/{job_id}").json()
            if s["status"] == "done":
                break
            assert s["status"] != "error", s
            time.sleep(0.5)
        assert client.get(f"/api/jobs/{job_id}").json()["status"] == "done"

        with open(SAMPLES / "sample_fa.pdf", "rb") as fh:
            r2 = client.post("/api/extract",
                             files={"file": ("sample_fa.pdf", fh)},
                             data={"interactive": "false"})
        assert r2.status_code == 200, r2.text
        assert main_mod.jobs[r2.json()["job_id"]][
            "send_to_telegram"] is True

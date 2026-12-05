"""Job persistence tests: a job created before a restart must still
answer its status and download afterwards (the hard requirement)."""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import app.main as main_mod
from app.main import app
from tests.make_samples import SAMPLES


def _upload_and_wait(client, path: Path, timeout=120):
    with open(path, "rb") as fh:
        r = client.post("/api/extract", files={"file": (path.name, fh)})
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


@pytest.fixture()
def isolated_jobs(tmp_path, monkeypatch):
    """Point the app at a temp JOBS_DIR for this test only."""
    jobs_dir = tmp_path / "jobs"
    jobs_dir.mkdir()
    monkeypatch.setattr(main_mod, "JOBS_DIR", jobs_dir)
    monkeypatch.setattr(main_mod, "BASE_DIR", tmp_path)
    yield jobs_dir
    # restore the in-memory registry for other tests
    main_mod.jobs.clear()


def test_job_survives_restart(isolated_jobs, tmp_path):
    """Create a job, restart the app (fresh lifespan), re-query it."""
    with TestClient(app) as client:
        job_id = _upload_and_wait(client, SAMPLES / "sample_fa.pdf")
        assert client.get(f"/api/jobs/{job_id}").json()["status"] == "done"
    # --- simulate a restart: drop the in-memory registry and rehydrate
    main_mod.jobs.clear()
    main_mod._rehydrate_jobs()
    with TestClient(app) as client:
        s = client.get(f"/api/jobs/{job_id}")
        assert s.status_code == 200, s.text
        assert s.json()["status"] == "done"
        d = client.get(f"/api/jobs/{job_id}/download")
        assert d.status_code == 200, d.text
        assert len(d.content) > 1000
        r = client.get(f"/api/jobs/{job_id}/result")
        assert r.status_code == 200
        assert r.json()["stats"]["pages"] == 2


def test_interrupted_job_rehydrates_as_error(isolated_jobs):
    """A job folder with metadata but no extracted.json is a failed job
    with a clear Persian message, not a bare 404."""
    job_dir = isolated_jobs / "deadbeef1234"
    job_dir.mkdir()
    (job_dir / "job.json").write_text(json.dumps(
        {"job_id": "deadbeef1234", "filename": "x.pdf",
         "status": "processing", "progress": 0.5,
         "message": "در حال استخراج..."}, ensure_ascii=False),
        encoding="utf-8")
    main_mod.jobs.clear()
    main_mod._rehydrate_jobs()
    with TestClient(app) as client:
        s = client.get("/api/jobs/deadbeef1234")
        assert s.status_code == 200, s.text
        assert s.json()["status"] == "error"
        assert "راه‌اندازی مجدد" in s.json().get("error", "")


def test_unknown_job_persian_404():
    with TestClient(app) as client:
        r = client.get("/api/jobs/no-such-job-123")
        assert r.status_code == 404
        assert "یافت نشد" in r.text

"""Image-loading tests: book.html served from the API AND the book.html
inside the downloaded ZIP opened from disk — every image must load."""

from __future__ import annotations

import io
import re
import time
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.main import app
from tests.make_samples import SAMPLES


@pytest.fixture(scope="module")
def client():
    return TestClient(app)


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


def test_images_served_book_html(client):
    """Served book.html: every images/... src fetches 200."""
    job_id = _upload_and_wait(client, SAMPLES / "sample_fa.pdf")
    b = client.get(f"/api/jobs/{job_id}/book.html")
    assert b.status_code == 200
    srcs = re.findall(r'src="(images/[^"]+)"', b.text)
    assert srcs, "no image srcs in served book.html"
    assert not re.search(r'src="/api/', b.text), "absolute /api/ srcs in book.html"
    for src in sorted(set(srcs)):
        r = client.get(f"/api/jobs/{job_id}/{src}")
        assert r.status_code == 200, f"image 404: {src}"
        assert len(r.content) > 0, f"empty image: {src}"


def test_images_zip_book_html(client, tmp_path):
    """ZIP book.html opened from disk: relative images/... paths exist."""
    job_id = _upload_and_wait(client, SAMPLES / "sample_fa.pdf")
    zr = client.get(f"/api/jobs/{job_id}/download")
    assert zr.status_code == 200
    zf = zipfile.ZipFile(io.BytesIO(zr.content))
    names = set(zf.namelist())
    assert "document.docx" in names, "docx missing from ZIP"
    html = zf.read("book.html").decode("utf-8")
    srcs = re.findall(r'src="(images/[^"]+)"', html)
    assert srcs, "no image srcs in ZIP book.html"
    for src in sorted(set(srcs)):
        assert src in names, f"image missing from ZIP: {src}"
        assert len(zf.read(src)) > 0, f"empty image in ZIP: {src}"
    # the ZIP's book.html opens from disk with its images alongside
    out_dir = tmp_path / "unzipped"
    zf.extractall(out_dir)
    disk_html = (out_dir / "book.html").read_text(encoding="utf-8")
    for src in sorted(set(re.findall(r'src="(images/[^"]+)"', disk_html))):
        assert (out_dir / src).exists(), f"missing on disk: {src}"


def test_docx_endpoint(client):
    job_id = _upload_and_wait(client, SAMPLES / "sample_fa.pdf")
    r = client.get(f"/api/jobs/{job_id}/document.docx")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith(
        "application/vnd.openxmlformats-officedocument.wordprocessingml")
    assert len(r.content) > 1000


def test_full_txt_endpoint(client):
    job_id = _upload_and_wait(client, SAMPLES / "sample_fa.pdf")
    r = client.get(f"/api/jobs/{job_id}/full.txt")
    assert r.status_code == 200
    assert "مطالعات" in r.text or "Extraction" in r.text

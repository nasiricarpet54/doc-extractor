"""Extract-from-URL tests: happy path, redirect, HTML without extension,
SSRF guard, port/scheme/content-type rejections.

A tiny local HTTP server serves the sample files. The SSRF guard blocks
loopback addresses, so the happy-path tests set the test-only escape hatch
DOC_EXTRACTOR_ALLOW_PRIVATE_HOSTS=1 (monkeypatched per test; never set in
production). The rejection tests run WITHOUT it.
"""

from __future__ import annotations

import asyncio
import ssl
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.fetch_url import UrlFetchError, _validate_url, fetch_url_to_file
from app.main import app
from tests.make_samples import FA_TITLE, SAMPLES


@pytest.fixture(scope="module")
def client():
    return TestClient(app)


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):  # noqa: D102 - keep test output quiet
        pass

    def do_GET(self):
        if self.path == "/sample_fa.pdf":
            data = (SAMPLES / "sample_fa.pdf").read_bytes()
            self._send(200, "application/pdf", data)
        elif self.path == "/page":
            data = (SAMPLES / "sample_fa.html").read_bytes()
            self._send(200, "text/html; charset=utf-8", data)
        elif self.path == "/pic.png":
            data = (SAMPLES / "chart.jpg").read_bytes()
            self._send(200, "image/png", data)
        elif self.path == "/redir":
            self.send_response(302)
            self.send_header("Location", "/sample_fa.pdf")
            self.end_headers()
        elif self.path == "/loop":
            self.send_response(302)
            self.send_header("Location", "/loop")
            self.end_headers()
        elif self.path == "/slow":
            # a slow host: the first byte arrives after 5 s. The endpoint
            # must return the job id at once, not wait for the download.
            time.sleep(5)
            data = (SAMPLES / "sample_fa.pdf").read_bytes()
            self._send(200, "application/pdf", data)
        else:
            self.send_response(404)
            self.end_headers()

    def _send(self, code, ctype, data):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


@pytest.fixture(scope="module")
def server_url():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()


def _extract_url_and_wait(client, url, timeout=120):
    r = client.post("/api/extract-url", json={"url": url})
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


def _extract_url_expect_error(client, url, timeout=120):
    """A link whose failure is found only during the download (bad
    content-type, redirect loop): the POST returns 200 at once and the
    job goes to "error" with a Persian reason."""
    r = client.post("/api/extract-url", json={"url": url})
    assert r.status_code == 200, r.text
    job_id = r.json()["job_id"]
    deadline = time.time() + timeout
    while time.time() < deadline:
        s = client.get(f"/api/jobs/{job_id}").json()
        if s["status"] == "error":
            return s.get("error") or ""
        if s["status"] == "done":
            raise AssertionError(f"job unexpectedly succeeded: {s}")
        time.sleep(0.5)
    raise AssertionError("job never errored")


def _all_text(result: dict) -> str:
    parts = []
    for page in result["pages"]:
        for b in page["blocks"]:
            if "text" in b:
                parts.append(b["text"])
            if b.get("type") == "table":
                for row in b["rows"]:
                    parts.extend(row)
    return "\n".join(parts)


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


# ---------------------------------------------------------------- happy path

def test_url_pdf_matches_upload(client, server_url, monkeypatch):
    monkeypatch.setenv("DOC_EXTRACTOR_ALLOW_PRIVATE_HOSTS", "1")
    job_id = _extract_url_and_wait(client, server_url + "/sample_fa.pdf")
    result = client.get(f"/api/jobs/{job_id}/result").json()
    assert result["stats"]["pages"] == 2
    assert FA_TITLE in _all_text(result)
    assert result["filename"] == "sample_fa.pdf"

    # same file via direct upload must give the same extraction
    up_id = _upload_and_wait(client, SAMPLES / "sample_fa.pdf")
    up = client.get(f"/api/jobs/{up_id}/result").json()
    assert up["stats"] == result["stats"]
    assert _all_text(up) == _all_text(result)


def test_url_redirect_followed(client, server_url, monkeypatch):
    monkeypatch.setenv("DOC_EXTRACTOR_ALLOW_PRIVATE_HOSTS", "1")
    job_id = _extract_url_and_wait(client, server_url + "/redir")
    result = client.get(f"/api/jobs/{job_id}/result").json()
    assert result["stats"]["pages"] == 2
    assert FA_TITLE in _all_text(result)


def test_url_html_without_extension(client, server_url, monkeypatch):
    monkeypatch.setenv("DOC_EXTRACTOR_ALLOW_PRIVATE_HOSTS", "1")
    job_id = _extract_url_and_wait(client, server_url + "/page")
    result = client.get(f"/api/jobs/{job_id}/result").json()
    assert FA_TITLE in _all_text(result)
    assert result["filename"].endswith(".html")


# ---------------------------------------------------------------- rejections

def test_url_rejects_ftp(client):
    r = client.post("/api/extract-url", json={"url": "ftp://example.com/x.pdf"})
    assert r.status_code == 400
    assert "http" in r.json()["detail"]


def test_url_rejects_loopback_ssrf(client, server_url):
    # no escape hatch: 127.0.0.1 must be blocked by the SSRF guard.
    # Port 80 (the default) is used so the port check does not fire first
    # and the loopback-address check is what rejects it.
    r = client.post("/api/extract-url",
                    json={"url": "http://127.0.0.1/sample_fa.pdf"})
    assert r.status_code == 400
    assert "داخلی" in r.json()["detail"] or "خصوصی" in r.json()["detail"]


def test_url_rejects_bad_port(client):
    r = client.post("/api/extract-url",
                    json={"url": "http://127.0.0.1:9999/x.pdf"})
    assert r.status_code == 400


def test_url_allows_port_8000():
    # Port 8000 passes validation (public host; DNS is not reached here).
    _validate_url("http://example.com:8000/x.pdf")
    _validate_url("https://example.com:8000/x.pdf")
    with pytest.raises(UrlFetchError):
        _validate_url("http://example.com:9999/x.pdf")


def test_url_rejects_unresolvable_host(client):
    r = client.post("/api/extract-url",
                    json={"url": "http://nonexistent.invalid/x.pdf"})
    assert r.status_code == 400


def test_url_rejects_image_content_type(client, server_url, monkeypatch):
    monkeypatch.setenv("DOC_EXTRACTOR_ALLOW_PRIVATE_HOSTS", "1")
    err = _extract_url_expect_error(client, server_url + "/pic.png")
    assert "PDF" in err


def test_url_rejects_redirect_loop(client, server_url, monkeypatch):
    monkeypatch.setenv("DOC_EXTRACTOR_ALLOW_PRIVATE_HOSTS", "1")
    err = _extract_url_expect_error(client, server_url + "/loop")
    assert "۵" in err or "هدایت" in err


def test_url_returns_immediately_for_slow_host(client, server_url,
                                               monkeypatch, tmp_path):
    # The endpoint must not wait for the download: with a 5 s-slow host
    # it returns the job id in well under 5 s. The endpoint is called
    # directly here because TestClient waits for background tasks before
    # returning (in production, uvicorn sends the response first).
    import app.main as main_mod
    from fastapi import BackgroundTasks

    monkeypatch.setenv("DOC_EXTRACTOR_ALLOW_PRIVATE_HOSTS", "1")
    jobs_dir = tmp_path / "jobs"
    jobs_dir.mkdir()
    monkeypatch.setattr(main_mod, "JOBS_DIR", jobs_dir)
    monkeypatch.setattr(main_mod, "BASE_DIR", tmp_path)

    async def _call():
        t0 = time.time()
        res = await main_mod.extract_url_endpoint(
            main_mod.UrlRequest(url=server_url + "/slow"),
            BackgroundTasks())
        return res, time.time() - t0

    res, elapsed = asyncio.run(_call())
    assert elapsed < 4.0, "endpoint waited for the download"
    job_id = res["job_id"]
    assert client.get(f"/api/jobs/{job_id}").json()["status"] \
        == "downloading"
    main_mod.jobs.clear()

    # and the full flow still finishes afterwards (through the API)
    job_id = _extract_url_and_wait(client, server_url + "/slow")
    result = client.get(f"/api/jobs/{job_id}/result").json()
    assert result["stats"]["pages"] == 2
    assert FA_TITLE in _all_text(result)


# ---------------------------------------------------------------- https regression

@pytest.fixture(scope="module")
def https_server(tmp_path_factory):
    """Local TLS server with a self-signed cert for 127.0.0.1.

    Yields (base_url, cert_path). The cert carries SAN IP:127.0.0.1 so a
    client context that trusts it verifies the hostname correctly.
    """
    d = tmp_path_factory.mktemp("https")
    cert, key = d / "cert.pem", d / "key.pem"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048",
                    "-keyout", str(key), "-out", str(cert),
                    "-days", "2", "-nodes",
                    "-subj", "/CN=127.0.0.1",
                    "-addext", "subjectAltName=IP:127.0.0.1"],
                   check=True, capture_output=True)
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    sctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    sctx.load_cert_chain(str(cert), str(key))
    srv.socket = sctx.wrap_socket(srv.socket, server_side=True)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    yield f"https://127.0.0.1:{srv.server_address[1]}", str(cert)
    srv.shutdown()


def test_url_https_download_works(monkeypatch, https_server, tmp_path, client):
    """Regression: every https:// link failed with
    "HTTPSConnection.__init__() got an unexpected keyword argument
    'server_hostname'" (fetch_url.py passed server_hostname= to a
    constructor that does not accept it). The download must go through the
    real code path — validated-IP connect with the hostname used for TLS
    SNI + certificate verification — and return the real bytes."""
    monkeypatch.setenv("DOC_EXTRACTOR_ALLOW_PRIVATE_HOSTS", "1")
    url, cert = https_server
    ctx = ssl.create_default_context(cafile=cert)
    path, filename = fetch_url_to_file(url + "/sample_fa.pdf", tmp_path,
                                       ssl_context=ctx)
    assert filename == "sample_fa.pdf"
    assert path.read_bytes() == (SAMPLES / "sample_fa.pdf").read_bytes()

    # end-to-end: the downloaded bytes extract like the direct upload
    saved = tmp_path / filename
    path.rename(saved)
    job_id = _upload_and_wait(client, saved)
    result = client.get(f"/api/jobs/{job_id}/result").json()
    assert result["stats"]["pages"] == 2
    assert FA_TITLE in _all_text(result)


# Phase 0.17.1 (Azmoonyar "download from link"): an exam-questions spec
# rides on the link job, and /api/validate-url checks a link without
# downloading it (the Mini App Worker uses it before its own .xlsx
# download, since a Worker cannot resolve DNS).


def test_extract_url_with_exam_spec(client, server_url, monkeypatch,
                                    tmp_path):
    # The spec is stored on the job (the endpoint is called directly,
    # like the slow-host test, so no download runs here).
    import app.main as main_mod
    from fastapi import BackgroundTasks

    monkeypatch.setenv("DOC_EXTRACTOR_ALLOW_PRIVATE_HOSTS", "1")
    jobs_dir = tmp_path / "jobs"
    jobs_dir.mkdir()
    monkeypatch.setattr(main_mod, "JOBS_DIR", jobs_dir)
    monkeypatch.setattr(main_mod, "BASE_DIR", tmp_path)

    async def _call():
        return await main_mod.extract_url_endpoint(
            main_mod.UrlRequest(url=server_url + "/sample_fa.pdf",
                                grade="آرایشگری", subject="ناخن",
                                exam_mode="extract", exam_count=12,
                                exam_chapter="فصل ۱",
                                exam_key_text="1-ب 2-الف"),
            BackgroundTasks())

    res = asyncio.run(_call())
    job_id = res["job_id"]
    try:
        spec = main_mod.jobs[job_id]["exam_questions_spec"]
        assert spec is not None
        assert spec["mode"] == "extract"
        assert spec["count"] == 12
        assert spec["grade"] == "آرایشگری"
        assert spec["subject"] == "ناخن"
        assert spec["chapter"] == "فصل ۱"
        assert spec["key"] == {1: "B", 2: "A"}  # parse_key_text normalizes Persian letters to Latin
    finally:
        main_mod.jobs.clear()


def test_extract_url_without_exam_mode_has_no_spec(monkeypatch, tmp_path):
    import app.main as main_mod
    from fastapi import BackgroundTasks

    monkeypatch.setenv("DOC_EXTRACTOR_ALLOW_PRIVATE_HOSTS", "1")
    jobs_dir = tmp_path / "jobs"
    jobs_dir.mkdir()
    monkeypatch.setattr(main_mod, "JOBS_DIR", jobs_dir)
    monkeypatch.setattr(main_mod, "BASE_DIR", tmp_path)

    async def _call():
        return await main_mod.extract_url_endpoint(
            main_mod.UrlRequest(url="http://127.0.0.1:9/sample_fa.pdf"),
            BackgroundTasks())

    res = asyncio.run(_call())
    try:
        assert main_mod.jobs[res["job_id"]]["exam_questions_spec"] is None
    finally:
        main_mod.jobs.clear()


def test_extract_url_rejects_bad_exam_mode(monkeypatch, tmp_path):
    import app.main as main_mod
    from fastapi import BackgroundTasks
    from fastapi.exceptions import HTTPException

    monkeypatch.setenv("DOC_EXTRACTOR_ALLOW_PRIVATE_HOSTS", "1")
    jobs_dir = tmp_path / "jobs"
    jobs_dir.mkdir()
    monkeypatch.setattr(main_mod, "JOBS_DIR", jobs_dir)
    monkeypatch.setattr(main_mod, "BASE_DIR", tmp_path)

    async def _call():
        return await main_mod.extract_url_endpoint(
            main_mod.UrlRequest(url="http://127.0.0.1:9/x.pdf",
                                exam_mode="bogus"),
            BackgroundTasks())

    with pytest.raises(HTTPException) as ei:
        asyncio.run(_call())
    assert ei.value.status_code == 400
    main_mod.jobs.clear()


def test_validate_url_ok_with_private_hatch(client, server_url, monkeypatch):
    monkeypatch.setenv("DOC_EXTRACTOR_ALLOW_PRIVATE_HOSTS", "1")
    r = client.post("/api/validate-url",
                    json={"url": server_url + "/sample_fa.pdf"})
    assert r.status_code == 200, r.text
    assert r.json() == {"ok": True}


def test_validate_url_rejects_loopback_without_hatch(client):
    r = client.post("/api/validate-url",
                    json={"url": "http://127.0.0.1/sample_fa.pdf"})
    assert r.status_code == 400
    assert "داخلی" in r.json()["detail"] or "خصوصی" in r.json()["detail"]


def test_validate_url_rejects_bad_scheme(client):
    r = client.post("/api/validate-url",
                    json={"url": "ftp://example.com/x.pdf"})
    assert r.status_code == 400
    assert "http" in r.json()["detail"]


def test_validate_url_rejects_unresolvable_host(client):
    r = client.post("/api/validate-url",
                    json={"url": "http://nonexistent.invalid/x.pdf"})
    assert r.status_code == 400


def test_validate_url_rejects_credentials(client):
    r = client.post("/api/validate-url",
                    json={"url": "https://user:pass@example.com/x.pdf"})
    assert r.status_code == 400

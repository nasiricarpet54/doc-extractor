"""Telegram bot tests: API-client layer against a local fake API server,
plus handler branches (size limits, URL routing) with mocked updates.

The fake server mimics the web API endpoints the bot uses — no real
extraction runs here. The full web suite (test_extract.py etc.) still runs
unchanged; these tests only cover the bot layer.
"""

from __future__ import annotations

import asyncio
import io
import json
import threading
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.bot import (
    EXAM_ASK,
    NOT_A_FILE,
    TOO_BIG_RECEIVE,
    UNSUPPORTED_TYPE,
    on_callback,
    on_document,
    on_exam_choice,
    on_text,
)
from app.bot_client import (
    ExtractorClient,
    ExtractorError,
    fmt_num,
    format_summary,
    is_file_url,
    receive_too_big,
    send_too_big,
    to_fa_digits,
    zip_members,
)

RESULT = {
    "filename": "book.pdf",
    "filetype": "pdf",
    "pages": [{"page": 1, "blocks": [{"type": "text", "text": "سلام دنیا"}]}],
    "images": [{"id": "img_001", "filename": "img_001.jpg", "page": 1}],
    "stats": {"pages": 120, "words": 19338, "images": 522, "tables": 29},
}


def _zip_bytes() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("full.txt", "سلام دنیا\n")
        zf.writestr("document.md", "# book.pdf\n")
        zf.writestr("book.html", "<html><body>book</body></html>")
        zf.writestr("extracted.json", json.dumps(RESULT, ensure_ascii=False))
        zf.writestr("tables/page1_table1.csv", "a,b\n1,2\n")
        zf.writestr("images/img_001.jpg", b"\xff\xd8\xff fake jpeg")
    return buf.getvalue()


ZIP_BYTES = _zip_bytes()
DOCX_BYTES = b"PK\x03\x04 fake docx"


class _Handler(BaseHTTPRequestHandler):
    polls = 0
    docx_ok = False

    def log_message(self, *args):  # noqa: D102 - keep test output quiet
        pass

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""
        if self.path == "/api/extract":
            if b"bad.pdf" in body:
                self._json(400, {"detail": "Unsupported file type: .pdf"})
            else:
                self._json(200, {"job_id": "job1"})
        elif self.path == "/api/extract-url":
            try:
                url = json.loads(body).get("url", "")
            except Exception:  # noqa: BLE001
                url = ""
            if "badtype" in url:
                self._json(400, {"detail": "نوع فایل این لینک پشتیبانی نمی‌شود"})
            else:
                self._json(200, {"job_id": "job1"})
        else:
            self.send_response(404)
            self.end_headers()

    def do_GET(self):
        if self.path == "/api/jobs/job1":
            type(self).polls += 1
            if type(self).polls < 3:
                self._json(200, {"job_id": "job1", "filename": "book.pdf",
                                 "status": "processing",
                                 "progress": 0.3 if type(self).polls == 1 else 0.7,
                                 "error": None})
            else:
                self._json(200, {"job_id": "job1", "filename": "book.pdf",
                                 "status": "done", "progress": 1.0,
                                 "error": None})
        elif self.path == "/api/jobs/errjob":
            self._json(200, {"job_id": "errjob", "filename": "x.pdf",
                             "status": "error", "progress": 0.5,
                             "error": "استخراج ناموفق شد"})
        elif self.path == "/api/jobs/job1/result":
            self._json(200, RESULT)
        elif self.path == "/api/jobs/job1/download":
            self._bytes(200, "application/zip", ZIP_BYTES)
        elif self.path == "/api/jobs/job1/document.docx":
            if type(self).docx_ok:
                self._bytes(200, "application/vnd.openxmlformats-officedocument.wordprocessingml.document", DOCX_BYTES)
            else:
                self._json(404, {"detail": "Not found"})
        else:
            self._json(404, {"detail": "Job not found"})

    def _json(self, code, payload):
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._bytes(code, "application/json", data)

    def _bytes(self, code, ctype, data):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


@pytest.fixture(scope="module")
def api_url():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()


@pytest.fixture(autouse=True)
def _reset_handler():
    _Handler.polls = 0
    _Handler.docx_ok = False


@pytest.fixture()
def client(api_url):
    return ExtractorClient(api_url)


def run(coro):
    return asyncio.run(coro)


# -- client: submission ----------------------------------------------------

def test_upload_returns_job_id(client):
    assert run(client.upload_file("book.pdf", b"%PDF fake")) == "job1"


def test_upload_bad_file_raises(client):
    with pytest.raises(ExtractorError, match="Unsupported file type"):
        run(client.upload_file("bad.pdf", b"junk"))


def test_extract_url_returns_job_id(client):
    assert run(client.extract_url("https://example.com/book.pdf")) == "job1"


def test_extract_url_bad_type_raises(client):
    with pytest.raises(ExtractorError, match="پشتیبانی نمی‌شود"):
        run(client.extract_url("https://example.com/badtype.png"))


# -- client: polling / results ----------------------------------------------

def test_wait_done_reports_progress(client):
    seen = []
    status = run(client.wait_done("job1", on_progress=seen.append,
                                  poll_interval=0.01))
    assert status["status"] == "done"
    assert seen == [0.3, 0.7, 1.0]


def test_wait_done_error_job_raises(client):
    with pytest.raises(ExtractorError, match="استخراج ناموفق شد"):
        run(client.wait_done("errjob", poll_interval=0.01))


def test_get_status_missing_job(client):
    with pytest.raises(ExtractorError, match="منقضی"):
        run(client.get_status("missing"))


def test_get_result_stats(client):
    result = run(client.get_result("job1"))
    assert result["stats"] == {"pages": 120, "words": 19338,
                               "images": 522, "tables": 29}


def test_download_zip_members(client):
    data = run(client.download_zip("job1"))
    members = zip_members(data)
    assert members["full.txt"] == "سلام دنیا\n".encode("utf-8")
    assert set(members) == {"full.txt", "document.md", "book.html",
                            "extracted.json"}


def test_docx_missing_returns_none(client):
    assert run(client.download_docx("job1")) is None


def test_docx_present_returns_bytes(client):
    _Handler.docx_ok = True
    assert run(client.download_docx("job1")) == DOCX_BYTES


def test_book_and_download_urls(client):
    assert client.book_url("job1").endswith("/api/jobs/job1/book.html")
    assert client.download_url("job1").endswith("/api/jobs/job1/download")


# -- formatting / detection -------------------------------------------------

def test_fa_digits_and_fmt_num():
    assert to_fa_digits("120 pages, 50%") == "۱۲۰ pages, ۵۰%"
    assert to_fa_digits("٠١٢٣") == "۰۱۲۳"
    assert fmt_num(19338) == "۱۹٬۳۳۸"
    assert fmt_num(120) == "۱۲۰"


def test_format_summary_persian():
    text = format_summary(RESULT)
    assert "۱۲۰" in text and "صفحه" in text
    assert "۱۹٬۳۳۸" in text and "کلمه" in text
    assert "۵۲۲" in text and "تصویر" in text
    assert "۲۹" in text and "جدول" in text


@pytest.mark.parametrize("text,expected", [
    ("https://example.com/book.pdf", True),
    ("http://x.ir/a.docx", True),
    ("  https://example.com/a.pdf  ", True),
    ("example.com/book.pdf", False),
    ("ftp://example.com/a.pdf", False),
    ("سلام", False),
    ("", False),
])
def test_is_file_url(text, expected):
    assert is_file_url(text) is expected


def test_size_limits():
    assert receive_too_big(20 * 1024 * 1024) is False
    assert receive_too_big(20 * 1024 * 1024 + 1) is True
    assert receive_too_big(None) is False
    assert send_too_big(50 * 1024 * 1024) is False
    assert send_too_big(50 * 1024 * 1024 + 1) is True


# -- handlers (mocked updates) ----------------------------------------------

class FakeMessage:
    def __init__(self, text=None, document=None):
        self.text = text
        self.document = document
        self.replies: list[str] = []
        self.edits: list[str] = []
        self.documents: list[tuple] = []

    async def reply_text(self, text, **kw):
        self.replies.append(text)
        self.status_msg = FakeMessage()
        return self.status_msg

    async def edit_text(self, text, reply_markup=None):
        self.edits.append(text)

    async def reply_document(self, document, filename):
        self.documents.append((filename, document.read()))


class FakeChat:
    def __init__(self):
        self.sent: list[str] = []
        self.documents: list[tuple] = []

    async def send_message(self, text, **kw):
        self.sent.append(text)

    async def send_document(self, document, filename):
        self.documents.append((filename, document.read()))


class FakeDoc:
    def __init__(self, file_name, file_size):
        self.file_name = file_name
        self.file_size = file_size
        self.file_id = "file-1"
        self.download_called = False

    async def get_file(self):
        self.download_called = True
        return self

    async def download_as_bytearray(self):
        return bytearray(b"%PDF fake")


class FakeQuery:
    def __init__(self, data, message=None):
        self.data = data
        self.message = message
        self.answers: list[tuple] = []

    async def answer(self, text=None, show_alert=False):
        self.answers.append((text, show_alert))


class FakeUpdate:
    def __init__(self, message=None, chat=None, query=None):
        self.message = message
        self.effective_chat = chat
        self.callback_query = query


class FakeContext:
    def __init__(self, client):
        self.bot_data = {"client": client}
        self.user_data = {}


def test_document_too_big_replies_limit_and_skips_api():
    doc = FakeDoc("big.pdf", 21 * 1024 * 1024)
    msg = FakeMessage(document=doc)
    update = FakeUpdate(message=msg)
    context = FakeContext(client=AsyncMock())
    run(on_document(update, context))
    assert msg.replies == [TOO_BIG_RECEIVE]
    assert doc.download_called is False
    context.bot_data["client"].upload_file.assert_not_called()


def test_document_unsupported_type():
    doc = FakeDoc("a.zip", 100)
    msg = FakeMessage(document=doc)
    run(on_document(FakeUpdate(message=msg), FakeContext(AsyncMock())))
    assert msg.replies == [UNSUPPORTED_TYPE]


def test_text_not_url_replies_hint():
    msg = FakeMessage(text="سلام")
    run(on_text(FakeUpdate(message=msg), FakeContext(AsyncMock())))
    assert msg.replies == [NOT_A_FILE]


def test_text_url_routes_to_extract_and_delivers_summary():
    """URL -> bot asks (exam save?) -> user taps «no» -> extract only."""
    async def _run():
        mock = AsyncMock()
        mock.extract_url.return_value = "job1"
        mock.wait_done.return_value = {"status": "done", "progress": 1.0}
        mock.get_result.return_value = RESULT
        mock.download_zip.return_value = ZIP_BYTES
        mock.download_docx.return_value = None
        # book_url is sync on the real client; an AsyncMock would leave a
        # never-awaited coroutine behind.
        mock.book_url = MagicMock(
            return_value="http://x/api/jobs/job1/book.html")
        mock.download_url.return_value = "http://x/api/jobs/job1/download"

        msg = FakeMessage(text="https://example.com/book.pdf")
        chat = FakeChat()
        update = FakeUpdate(message=msg, chat=chat)
        ctx = FakeContext(mock)
        await on_text(update, ctx)
        assert msg.replies == [EXAM_ASK]
        mock.extract_url.assert_not_awaited()
        # user taps «فقط استخراج شود» on the question message
        query = FakeQuery("exam:no", message=msg.status_msg)
        await on_exam_choice(FakeUpdate(chat=chat, query=query), ctx)
        # The handler runs the job inline; let any spawned task finish.
        for _ in range(50):
            pending = [t for t in asyncio.all_tasks()
                       if t is not asyncio.current_task()]
            if not pending:
                break
            await asyncio.gather(*pending)
            await asyncio.sleep(0)
        mock.extract_url.assert_awaited_once_with(
            "https://example.com/book.pdf", False, "", "",
            interactive=True, ai_provider="", translate=False,
            translate_lang="fa")
        assert any("۱۲۰" in e and "صفحه" in e
                   for e in msg.status_msg.edits), msg.status_msg.edits
        sent_names = {name for name, _ in chat.documents}
        assert sent_names == {"book-extracted.txt", "book-extracted.md",
                              "book-book.html", "book-extracted.json",
                              "book-extracted.zip"}

    run(_run())


def test_callback_txt_sends_member():
    async def _run():
        mock = AsyncMock()
        mock.download_zip.return_value = ZIP_BYTES
        chat = FakeChat()
        query = FakeQuery("dl:txt:job1")
        update = FakeUpdate(chat=chat, query=query)
        await on_callback(update, FakeContext(mock))
        assert query.answers == [(None, False)]
        assert chat.documents[0][0] == "extracted-job1.txt"
        assert chat.documents[0][1].startswith("سلام".encode("utf-8"))

    run(_run())


def test_callback_docx_missing_alerts():
    async def _run():
        mock = AsyncMock()
        mock.download_docx.return_value = None
        chat = FakeChat()
        query = FakeQuery("dl:docx:job1")
        await on_callback(FakeUpdate(chat=chat, query=query),
                          FakeContext(mock))
        assert any(text and "Word" in text and alert
                   for text, alert in query.answers)  # show_alert
        assert chat.documents == []

    run(_run())

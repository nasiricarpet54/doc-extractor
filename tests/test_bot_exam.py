"""Tests for the Telegram bot exam-database choice.

The bot asks (inline yes/no) before extracting, and only then asks for
grade + subject. Default / «no» means: extract only, nothing saved.
"""

from __future__ import annotations

import asyncio
import io
import zipfile
from unittest.mock import AsyncMock, MagicMock

import pytest
from telegram import InlineKeyboardMarkup
from telegram.error import BadRequest

from app.bot import (
    ASK_GRADE_SUBJECT,
    ERROR_TEXT,
    EXAM_ASK,
    EXAM_EXPIRED,
    _parse_grade_subject,
    on_callback,
    on_document,
    on_error,
    on_exam_choice,
    on_text,
    start,
)
from app.bot_client import ExtractorClient

RESULT = {
    "filename": "book.pdf",
    "stats": {"pages": 120, "words": 15501, "images": 543, "tables": 23},
    "pages": [],
}


class FakeMessage:
    def __init__(self, text=None, document=None):
        self.text = text
        self.document = document
        self.replies = []
        self.edits = []
        self.reply_markups = []

    async def reply_text(self, text, reply_markup=None):
        self.replies.append(text)
        self.reply_markups.append(reply_markup)
        status = FakeMessage()
        self.status_msg = status
        return status

    async def edit_text(self, text, reply_markup=None):
        self.edits.append(text)
        self.reply_markups.append(reply_markup)

    async def reply_document(self, document, filename):
        self.reply_documents = getattr(self, "reply_documents", [])
        self.reply_documents.append((filename, document))


class FakeDoc:
    def __init__(self, name="book.pdf", size=1000, file_id="file-1"):
        self.file_name = name
        self.file_size = size
        self.file_id = file_id


class FakeTGFile:
    def __init__(self, data=b"%PDF-1.4 fake"):
        self.data = data

    async def download_as_bytearray(self):
        return bytearray(self.data)


class FakeBot:
    def __init__(self, data=b"%PDF-1.4 fake"):
        self.data = data

    async def get_file(self, file_id):
        assert file_id == "file-1"
        return FakeTGFile(self.data)


class FakeChat:
    def __init__(self):
        self.sent = []
        self.documents = []

    async def send_message(self, text, **kwargs):
        self.sent.append(text)

    async def send_document(self, document, filename, **kwargs):
        self.documents.append((filename, document.read()))


class FakeQuery:
    def __init__(self, data, message=None):
        self.data = data
        self.message = message or FakeMessage()
        self.answers = []

    async def answer(self, text=None, show_alert=False):
        # Mirror Telegram: a callback query can be answered exactly once;
        # a second answer() is rejected with 400 BadRequest.
        if self.answers:
            raise BadRequest("Query is too old and response timeout "
                             "expired or query id is invalid")
        self.answers.append((text, show_alert))


class FakeContext:
    def __init__(self, client):
        self.bot_data = {"client": client}
        self.user_data = {}
        self.bot = FakeBot()


def run(coro):
    return asyncio.run(coro)


def _zip_bytes() -> bytes:
    """A minimal valid extraction ZIP (full.txt + md + html + json)."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("full.txt", "متن کامل")
        zf.writestr("document.md", "# doc")
        zf.writestr("book.html", "<html></html>")
        zf.writestr("extracted.json", "{}")
    return buf.getvalue()


def _mock_client():
    client = AsyncMock(spec=ExtractorClient)
    client.wait_done.return_value = None
    client.get_result.return_value = RESULT
    client.download_zip.return_value = _zip_bytes()
    client.download_docx.return_value = b"PK\x03\x04docx"
    client.base_url = "http://localhost"
    return client


def _update(msg=None, query=None):
    update = MagicMock()
    update.message = msg
    update.callback_query = query
    update.effective_chat = FakeChat()
    return update


def _drain():
    tasks = [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]
    return asyncio.gather(*tasks, return_exceptions=True)


# --------------------------------------------------------------------------
# parsing
# --------------------------------------------------------------------------

def test_parse_grade_subject():
    assert _parse_grade_subject("چهارم مطالعات اجتماعی") == (
        "چهارم", "مطالعات اجتماعی")
    assert _parse_grade_subject("پایه چهارم ریاضی") == ("چهارم", "ریاضی")
    assert _parse_grade_subject("چهارم") is None
    assert _parse_grade_subject("") is None


# --------------------------------------------------------------------------
# ask-first flow
# --------------------------------------------------------------------------

def test_document_asks_before_extracting():
    run(_test_document_asks_before_extracting())


async def _test_document_asks_before_extracting():
    client = _mock_client()
    ctx = FakeContext(client)
    msg = FakeMessage(document=FakeDoc())
    await on_document(_update(msg=msg), ctx)
    assert ctx.user_data["pending"] == {
        "kind": "file", "file_id": "file-1", "file_name": "book.pdf"}
    assert msg.replies == [EXAM_ASK]
    markup = msg.reply_markups[0]
    assert isinstance(markup, InlineKeyboardMarkup)
    callbacks = [b.callback_data
                 for row in markup.inline_keyboard for b in row]
    assert callbacks == ["exam:yes", "exam:no"]
    client.upload_file.assert_not_awaited()


def test_url_asks_before_extracting():
    run(_test_url_asks_before_extracting())


async def _test_url_asks_before_extracting():
    client = _mock_client()
    ctx = FakeContext(client)
    msg = FakeMessage(text="https://example.com/book.pdf")
    await on_text(_update(msg=msg), ctx)
    assert ctx.user_data["pending"] == {
        "kind": "url", "url": "https://example.com/book.pdf"}
    assert msg.replies == [EXAM_ASK]
    client.extract_url.assert_not_awaited()


def test_exam_no_extracts_with_save_off():
    run(_test_exam_no_extracts_with_save_off())


async def _test_exam_no_extracts_with_save_off():
    client = _mock_client()
    client.upload_file.return_value = "job1"
    ctx = FakeContext(client)
    ctx.user_data["pending"] = {"kind": "file", "file_id": "file-1",
                                "file_name": "book.pdf"}
    msg = FakeMessage()
    query = FakeQuery("exam:no", message=msg)
    await on_exam_choice(_update(query=query), ctx)
    await _drain()
    client.upload_file.assert_awaited_once_with(
        "book.pdf", b"%PDF-1.4 fake", False, "", "",
        interactive=True, ai_provider="", translate=False,
        translate_lang="fa")
    assert ctx.user_data.get("pending") is None
    # summary edit mentions the page count
    assert any("۱۲۰" in e or "120" in e for e in msg.edits)


def test_exam_yes_asks_grade_then_extracts_with_save_on():
    run(_test_exam_yes_asks_grade_then_extracts_with_save_on())


async def _test_exam_yes_asks_grade_then_extracts_with_save_on():
    client = _mock_client()
    client.upload_file.return_value = "job1"
    client.get_status.return_value = {
        "exam": {"status": "ready", "chapters": 2, "images": 5,
                 "chapter_files": ["a.txt", "b.txt"]}}
    client.download_exam_bundle.return_value = b"PK\x03\x04bundle"
    ctx = FakeContext(client)
    ctx.user_data["pending"] = {"kind": "file", "file_id": "file-1",
                                "file_name": "book.pdf"}
    msg = FakeMessage()
    query = FakeQuery("exam:yes", message=msg)
    await on_exam_choice(_update(query=query), ctx)
    assert ctx.user_data["awaiting_grade_subject"] is True
    assert msg.edits == [ASK_GRADE_SUBJECT]
    client.upload_file.assert_not_awaited()
    # user answers grade + subject
    reply = FakeMessage(text="چهارم مطالعات اجتماعی")
    update = _update(msg=reply)
    update.effective_chat = FakeChat()
    await on_text(update, ctx)
    await _drain()
    client.upload_file.assert_awaited_once_with(
        "book.pdf", b"%PDF-1.4 fake", True, "چهارم", "مطالعات اجتماعی",
        interactive=True, ai_provider="", translate=False,
        translate_lang="fa")
    # bundle was delivered to the chat
    assert any("بستهٔ آزمون" in s for s in update.effective_chat.sent)
    assert any(n.endswith("-exam-bundle.zip")
               for n, _ in update.effective_chat.documents)


def test_grade_subject_invalid_asks_again():
    run(_test_grade_subject_invalid_asks_again())


async def _test_grade_subject_invalid_asks_again():
    client = _mock_client()
    ctx = FakeContext(client)
    ctx.user_data["awaiting_grade_subject"] = True
    ctx.user_data["pending"] = {"kind": "url",
                                "url": "https://example.com/book.pdf"}
    msg = FakeMessage(text="چهارم")
    await on_text(_update(msg=msg), ctx)
    assert any("پایه و درس" in r for r in msg.replies)
    client.extract_url.assert_not_awaited()
    assert ctx.user_data.get("awaiting_grade_subject") is True


def test_exam_choice_without_pending_shows_alert():
    run(_test_exam_choice_without_pending_shows_alert())


async def _test_exam_choice_without_pending_shows_alert():
    client = _mock_client()
    ctx = FakeContext(client)
    query = FakeQuery("exam:yes")
    await on_exam_choice(_update(query=query), ctx)
    # Exactly one answer, carrying the alert (a second answer() would
    # raise BadRequest, like Telegram does for a re-answered query).
    assert query.answers == [(EXAM_EXPIRED, True)]
    client.upload_file.assert_not_awaited()
    client.extract_url.assert_not_awaited()


def test_exam_no_without_pending_shows_alert():
    run(_test_exam_no_without_pending_shows_alert())


async def _test_exam_no_without_pending_shows_alert():
    # Regression: tapping «فقط استخراج شود» after a bot restart (pending
    # is in-memory, so it is gone) died silently — the handler answered
    # the query twice and Telegram rejected the second answer.
    client = _mock_client()
    ctx = FakeContext(client)
    query = FakeQuery("exam:no")
    await on_exam_choice(_update(query=query), ctx)
    assert query.answers == [(EXAM_EXPIRED, True)]
    client.upload_file.assert_not_awaited()
    client.extract_url.assert_not_awaited()


def test_exam_no_with_pending_starts_extraction():
    run(_test_exam_no_with_pending_starts_extraction())


async def _test_exam_no_with_pending_starts_extraction():
    client = _mock_client()
    ctx = FakeContext(client)
    ctx.user_data["pending"] = {"kind": "url",
                                "url": "https://example.com/book.pdf"}
    query = FakeQuery("exam:no")
    await on_exam_choice(_update(query=query), ctx)
    assert query.answers == [(None, False)]
    client.extract_url.assert_awaited_once()
    await _drain()


# --------------------------------------------------------------------------
# exam bundle delivery
# --------------------------------------------------------------------------

def test_exam_error_reported_to_chat():
    run(_test_exam_error_reported_to_chat())


async def _test_exam_error_reported_to_chat():
    client = _mock_client()
    client.upload_file.return_value = "job1"
    client.get_status.return_value = {
        "exam": {"status": "error",
                 "error": "فهرست کتاب پیدا نشد."}}
    ctx = FakeContext(client)
    ctx.user_data["pending"] = {"kind": "url",
                                "url": "https://example.com/book.pdf"}
    update = _update(query=FakeQuery("exam:yes"))
    await on_exam_choice(update, ctx)
    reply = FakeMessage(text="سوم ریاضی")
    update2 = _update(msg=reply)
    chat = FakeChat()
    update2.effective_chat = chat
    await on_text(update2, ctx)
    await _drain()
    assert any("فهرست کتاب پیدا نشد" in s for s in chat.sent)
    client.download_exam_bundle.assert_not_awaited()


def test_dl_exam_callback_sends_bundle():
    run(_test_dl_exam_callback_sends_bundle())


async def _test_dl_exam_callback_sends_bundle():
    client = _mock_client()
    client.download_exam_bundle.return_value = b"PK\x03\x04bundle"
    ctx = FakeContext(client)
    query = FakeQuery("dl:exam:job1")
    update = _update(query=query)
    chat = FakeChat()
    update.effective_chat = chat
    await on_callback(update, ctx)
    assert query.answers == [(None, False)]
    assert any(n.endswith("-exam-bundle.zip")
               for n, _ in chat.documents)


def test_dl_exam_callback_missing_bundle_alerts():
    run(_test_dl_exam_callback_missing_bundle_alerts())


async def _test_dl_exam_callback_missing_bundle_alerts():
    client = _mock_client()
    client.download_exam_bundle.return_value = None
    ctx = FakeContext(client)
    query = FakeQuery("dl:exam:job1")
    await on_callback(_update(query=query), ctx)
    # Exactly one answer, carrying the alert (a second answer() would
    # raise BadRequest, like Telegram does for a re-answered query).
    assert query.answers == [("بستهٔ فصل‌ها برای این کار موجود نیست.", True)]


# --------------------------------------------------------------------------
# stale answers, error handler, version marker
# --------------------------------------------------------------------------

class StaleQuery(FakeQuery):
    """A callback query Telegram already rejected (too old)."""

    async def answer(self, text=None, show_alert=False):
        raise BadRequest("Query is too old and response timeout "
                         "expired or query id is invalid")


def test_exam_no_stale_answer_still_extracts():
    run(_test_exam_no_stale_answer_still_extracts())


async def _test_exam_no_stale_answer_still_extracts():
    # If Telegram rejects answer() (stale query), the handler must still
    # proceed — the user waits for the extraction, not the tap
    # confirmation.
    client = _mock_client()
    client.upload_file.return_value = "job1"
    ctx = FakeContext(client)
    ctx.user_data["pending"] = {"kind": "file", "file_id": "file-1",
                                "file_name": "book.pdf"}
    msg = FakeMessage()
    query = StaleQuery("exam:no", message=msg)
    await on_exam_choice(_update(query=query), ctx)
    await _drain()
    client.upload_file.assert_awaited_once()
    assert any("۱۲۰" in e or "120" in e for e in msg.edits)


def test_exam_yes_stale_answer_still_asks_grade():
    run(_test_exam_yes_stale_answer_still_asks_grade())


async def _test_exam_yes_stale_answer_still_asks_grade():
    client = _mock_client()
    ctx = FakeContext(client)
    ctx.user_data["pending"] = {"kind": "file", "file_id": "file-1",
                                "file_name": "book.pdf"}
    msg = FakeMessage()
    query = StaleQuery("exam:yes", message=msg)
    await on_exam_choice(_update(query=query), ctx)
    assert ctx.user_data["awaiting_grade_subject"] is True
    assert msg.edits == [ASK_GRADE_SUBJECT]


def test_exam_expired_stale_answer_edits_message():
    run(_test_exam_expired_stale_answer_edits_message())


async def _test_exam_expired_stale_answer_edits_message():
    # No pending AND the alert itself is rejected: the notice must still
    # reach the user, by editing the question message.
    client = _mock_client()
    ctx = FakeContext(client)
    query = StaleQuery("exam:no")
    await on_exam_choice(_update(query=query), ctx)
    assert query.message.edits == [EXAM_EXPIRED]
    client.upload_file.assert_not_awaited()


def test_dl_callback_stale_answer_still_sends():
    run(_test_dl_callback_stale_answer_still_sends())


async def _test_dl_callback_stale_answer_still_sends():
    client = _mock_client()
    ctx = FakeContext(client)
    query = StaleQuery("dl:txt:job1")
    update = _update(query=query)
    chat = FakeChat()
    update.effective_chat = chat
    await on_callback(update, ctx)
    assert any(n.endswith(".txt") for n, _ in chat.documents)


def test_error_handler_notifies_chat():
    run(_test_error_handler_notifies_chat())


async def _test_error_handler_notifies_chat():
    ctx = FakeContext(_mock_client())
    ctx.error = RuntimeError("boom")
    update = _update()
    await on_error(update, ctx)
    assert update.effective_chat.sent == [ERROR_TEXT]


def test_error_handler_without_update_does_not_crash():
    run(_test_error_handler_without_update_does_not_crash())


async def _test_error_handler_without_update_does_not_crash():
    ctx = FakeContext(_mock_client())
    ctx.error = RuntimeError("boom")
    await on_error(None, ctx)


def test_start_shows_version(monkeypatch):
    monkeypatch.setenv("RAILWAY_GIT_COMMIT_SHA", "abcdef1234567890")
    run(_test_start_shows_version())


async def _test_start_shows_version():
    ctx = FakeContext(_mock_client())
    msg = FakeMessage(text="/start")
    await start(_update(msg=msg), ctx)
    assert msg.replies[0].endswith("نسخهٔ ربات: abcdef1")


def test_start_version_defaults_to_local(monkeypatch):
    monkeypatch.delenv("RAILWAY_GIT_COMMIT_SHA", raising=False)
    run(_test_start_version_defaults_to_local())


async def _test_start_version_defaults_to_local():
    ctx = FakeContext(_mock_client())
    msg = FakeMessage(text="/start")
    await start(_update(msg=msg), ctx)
    assert msg.replies[0].endswith("نسخهٔ ربات: local")

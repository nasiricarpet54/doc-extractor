"""Tests for the bot's /ai and /translate commands and the interactive
layer wiring: provider choice among server-configured providers only
(never asks for a key), translation choice, and translated.txt delivery."""

from __future__ import annotations

import asyncio
import io
import zipfile
from unittest.mock import AsyncMock, MagicMock

from telegram import InlineKeyboardMarkup

from app.bot import (
    AI_NONE,
    ai_cmd,
    on_ai_choice,
    on_translate_choice,
    translate_cmd,
)
from app.bot_client import ExtractorClient, format_ai_note
from tests.test_bot_exam import (
    RESULT,
    FakeChat,
    FakeContext,
    FakeMessage,
    FakeQuery,
    StaleQuery,
    _drain,
    _mock_client,
    _update,
    _zip_bytes,
    run,
)


def _callbacks(markup):
    return [b.callback_data
            for row in markup.inline_keyboard for b in row]


def test_ai_cmd_lists_configured_providers_only():
    run(_test_ai_cmd_lists_configured_providers_only())


async def _test_ai_cmd_lists_configured_providers_only():
    client = _mock_client()
    client.get_providers.return_value = [
        {"id": "gemini", "label": "Gemini"},
        {"id": "openai", "label": "OpenAI"}]
    ctx = FakeContext(client)
    msg = FakeMessage(text="/ai")
    await ai_cmd(_update(msg=msg), ctx)
    markup = msg.reply_markups[0]
    assert isinstance(markup, InlineKeyboardMarkup)
    assert _callbacks(markup) == ["ai:gemini", "ai:openai", "ai:off"]
    # no key is ever mentioned
    assert "کلید" not in msg.replies[0]
    client.get_providers.assert_awaited_once()


def test_ai_cmd_no_providers():
    run(_test_ai_cmd_no_providers())


async def _test_ai_cmd_no_providers():
    client = _mock_client()
    client.get_providers.return_value = []
    ctx = FakeContext(client)
    msg = FakeMessage(text="/ai")
    await ai_cmd(_update(msg=msg), ctx)
    assert msg.replies[0].startswith(AI_NONE)
    assert "نسخهٔ ربات: " in msg.replies[0]
    assert msg.reply_markups[0] is None


def test_ai_choice_stores_provider():
    run(_test_ai_choice_stores_provider())


async def _test_ai_choice_stores_provider():
    client = _mock_client()
    ctx = FakeContext(client)
    msg = FakeMessage()
    await on_ai_choice(_update(query=FakeQuery("ai:deepseek", message=msg)),
                       ctx)
    assert ctx.user_data["ai_provider"] == "deepseek"
    assert ctx.user_data["interactive"] is True
    await on_ai_choice(_update(query=FakeQuery("ai:off", message=msg)), ctx)
    assert ctx.user_data["interactive"] is False
    assert ctx.user_data["ai_provider"] == ""


def test_translate_choice_stores_language():
    run(_test_translate_choice_stores_language())


async def _test_translate_choice_stores_language():
    client = _mock_client()
    ctx = FakeContext(client)
    msg = FakeMessage(text="/translate")
    await translate_cmd(_update(msg=msg), ctx)
    assert _callbacks(msg.reply_markups[0]) == [
        "tr:off", "tr:fa", "tr:en", "tr:ar"]
    await on_translate_choice(
        _update(query=FakeQuery("tr:en", message=msg)), ctx)
    assert ctx.user_data["translate"] is True
    assert ctx.user_data["translate_lang"] == "en"
    await on_translate_choice(
        _update(query=FakeQuery("tr:off", message=msg)), ctx)
    assert ctx.user_data["translate"] is False


def test_ai_choice_stale_answer_still_stores():
    run(_test_ai_choice_stale_answer_still_stores())


async def _test_ai_choice_stale_answer_still_stores():
    # A rejected answer() must not stop the choice from being stored.
    client = _mock_client()
    ctx = FakeContext(client)
    msg = FakeMessage()
    await on_ai_choice(_update(query=StaleQuery("ai:deepseek", message=msg)),
                       ctx)
    assert ctx.user_data["ai_provider"] == "deepseek"
    assert ctx.user_data["interactive"] is True
    assert "deepseek" in msg.edits[0]


def test_translate_choice_stale_answer_still_stores():
    run(_test_translate_choice_stale_answer_still_stores())


async def _test_translate_choice_stale_answer_still_stores():
    client = _mock_client()
    ctx = FakeContext(client)
    msg = FakeMessage()
    await on_translate_choice(
        _update(query=StaleQuery("tr:fa", message=msg)), ctx)
    assert ctx.user_data["translate"] is True
    assert ctx.user_data["translate_lang"] == "fa"
    assert msg.edits == ["ترجمه روشن شد: فارسی"]


def test_ai_settings_flow_through_to_upload():
    run(_test_ai_settings_flow_through_to_upload())


async def _test_ai_settings_flow_through_to_upload():
    """The user's /ai + /translate choices reach the API call."""
    from app.bot import _start_pending

    client = _mock_client()
    client.upload_file.return_value = "job1"
    client.wait_done.return_value = {"status": "done"}
    client.get_status.return_value = {}
    client.download_translated.return_value = None
    ctx = FakeContext(client)
    ctx.user_data["ai_provider"] = "openai"
    ctx.user_data["translate"] = True
    ctx.user_data["translate_lang"] = "ar"
    status_msg = FakeMessage()
    pending = {"kind": "file", "file_id": "file-1",
               "file_name": "book.pdf"}
    await _start_pending(_update(msg=FakeMessage()), ctx, status_msg,
                         pending)
    await _drain()
    client.upload_file.assert_awaited_once_with(
        "book.pdf", b"%PDF-1.4 fake", False, "", "",
        interactive=True, ai_provider="openai", translate=True,
        translate_lang="ar")


def test_translated_txt_is_sent_when_available():
    run(_test_translated_txt_is_sent_when_available())


async def _test_translated_txt_is_sent_when_available():
    from app.bot import _run_job

    client = _mock_client()
    client.wait_done.return_value = {
        "status": "done",
        "ai": {"concepts": 5, "chapters": 2, "provider": "gemini"},
        "translation": {"available": True, "lang": "fa"}}
    client.download_translated.return_value = "ترجمهٔ آزمایشی".encode()
    ctx = FakeContext(client)
    update = _update(msg=FakeMessage())
    chat = FakeChat()
    update.effective_chat = chat
    status_msg = FakeMessage()
    await _run_job(update, ctx, status_msg, "job1", "book.pdf")
    await _drain()
    # the summary mentions the interactive book
    assert any("۵ مفهوم" in e for e in status_msg.edits)
    # translated.txt arrives as its own document
    names = [name for name, _ in chat.documents]
    assert "book-translated.txt" in names
    assert "book-extracted.txt" in names


def test_translated_txt_skipped_when_missing():
    run(_test_translated_txt_skipped_when_missing())


async def _test_translated_txt_skipped_when_missing():
    from app.bot import _run_job

    client = _mock_client()
    client.wait_done.return_value = {"status": "done"}
    ctx = FakeContext(client)
    update = _update(msg=FakeMessage())
    chat = FakeChat()
    update.effective_chat = chat
    status_msg = FakeMessage()
    await _run_job(update, ctx, status_msg, "job1", "book.pdf")
    await _drain()
    names = [name for name, _ in chat.documents]
    assert "book-translated.txt" not in names
    assert client.download_translated.assert_not_awaited


def test_format_ai_note():
    assert format_ai_note({}) == ""
    assert format_ai_note({"ai": {"concepts": 0, "chapters": 0}}) == ""
    note = format_ai_note({"ai": {"concepts": 12, "chapters": 3},
                           "translation": {"available": True}})
    assert "۱۲ مفهوم" in note
    assert "ترجمه" in note

"""Doc Extractor Telegram bot — thin client over the web API.

Runs as a separate service: ``python -m app.bot``.

Config only from env (never put the token in the repo):
    TELEGRAM_BOT_TOKEN  (required) — from @BotFather
    DOC_EXTRACTOR_URL   (optional) — default is the live Railway web app

Flow: user sends a file (or a file link) -> upload to POST /api/extract
(or POST /api/extract-url) -> poll GET /api/jobs/{id} with a live progress
message -> on done, send the Persian summary + the output files as Telegram
documents, with inline buttons to re-download them.

Telegram limits: receiving a file via the Bot API caps at 20 MB (bigger
files must come as a link, which the API accepts up to 100 MB); sending a
file caps at 50 MB (bigger outputs are offered as a web download link).
"""

from __future__ import annotations

import asyncio
import io
import logging
import os
from pathlib import Path

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import BadRequest
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)
from telegram.request import HTTPXRequest

from app.bot_client import (
    DEFAULT_BASE_URL,
    SUPPORTED_EXTS,
    ExtractorClient,
    ExtractorError,
    fmt_num,
    format_ai_note,
    format_summary,
    is_file_url,
    receive_too_big,
    send_too_big,
    to_fa_digits,
    zip_members,
)

logger = logging.getLogger("doc_extractor_bot")

START_TEXT = """سلام! من ربات استخراج‌کنندهٔ سند هستم.

یک فایل بفرست (PDF، Word ،EPUB ،HTML ،TXT یا Markdown) یا لینک مستقیم فایل را بفرست تا متن کامل، جدول‌ها و تصاویرش را دقیقاً عین فایل اصلی استخراج کنم.

خروجی‌ها: متن کامل (TXT)، نسخهٔ Markdown، صفحهٔ وب کتاب (book.html)، JSON ساخت‌یافته، فایل Word و ZIP کامل.

وقتی فایل می‌فرستی، می‌پرسم که در دیتابیس آزمون‌ساز هم ذخیره شود یا نه؛ اگر بله، کتاب به فایل هر درس تقسیم می‌شود (با نام دقیق هر فصل) و همراه تصاویر واقعی‌اش در یک بسته می‌آید تا در بانک سؤال ذخیره شود. اگر نه، فقط استخراج می‌شود و بعد از ۲ ساعت پاک می‌شود.

محدودیت تلگرام: فایل‌های بزرگ‌تر از ۲۰ مگابایت را نمی‌توانم از تلگرام بگیرم — برای آن‌ها لینک دانلود فایل را بفرست (تا ۱۰۰ مگابایت)."""

HELP_TEXT = START_TEXT + """

دستورها:
/start — شروع و راهنما
/help — همین راهنما
/ai — انتخاب هوش مصنوعی کتاب تعاملی (فقط از بین هوش‌های تنظیم‌شده روی سرور)
/translate — ترجمهٔ متن کتاب (خاموش، فارسی، انگلیسی یا عربی)

فایل‌های پشتیبانی‌شده: PDF ،DOCX ،EPUB ،HTML ،TXT ،MD."""

AI_NONE = ("روی سرور هیچ هوش مصنوعی‌ای تنظیم نشده است؛ کتاب به شکل سادهٔ "
           "همیشگی ساخته می‌شود (بدون توضیح مفاهیم).")

AI_PICK = ("کدام هوش مصنوعی مفاهیم کتاب را توضیح بدهد؟\n"
           "انتخابت برای فایل‌های بعدی هم می‌ماند.")

TRANSLATE_PICK = ("متن کتاب به چه زبانی ترجمه شود؟\n"
                  "متن اصلی همیشه دست‌نخورده می‌ماند و ترجمه در صفحهٔ کتاب "
                  "با دکمهٔ «ترجمه» دیده می‌شود؛ فایل ترجمه هم جداگانه می‌آید.")

TRANSLATE_LANGS = (("fa", "فارسی"), ("en", "English"), ("ar", "العربية"))

UNSUPPORTED_TYPE = ("نوع این فایل پشتیبانی نمی‌شود. فقط این‌ها: "
                    "PDF ،DOCX ،EPUB ،HTML ،TXT ،MD.")

TOO_BIG_RECEIVE = ("این فایل بزرگ‌تر از ۲۰ مگابایت است و تلگرام آن را به ربات "
                   "نمی‌رساند. لطفاً لینک دانلود مستقیم همین فایل را بفرست "
                   "(تا ۱۰۰ مگابایت).")

NOT_A_FILE = "لطفاً یک فایل بفرست یا لینک مستقیم فایل را بفرست."

PHOTO_HINT = ("برای استخراج متن عکس، آن را به‌صورت فایل بفرست (در تلگرام: "
              "ارسال به‌صورت File، نه Photo). اگر سند اسکن‌شده است، همان "
              "فایل PDF را بفرست تا صفحاتش OCR شوند.")


EXAM_ASK = ("این فایل در دیتابیس آزمون‌ساز هم ذخیره شود؟\n"
            "اگر «بله» را بزنی، کتاب به فایل هر درس تقسیم می‌شود و همراه "
            "تصاویر واقعی‌اش در یک بستهٔ آماده می‌آید تا در بانک سؤال ذخیره شود. "
            "اگر «نه» را بزنی، فقط استخراج می‌شود و بعد از ۲ ساعت پاک می‌شود.")

ASK_GRADE_SUBJECT = ("پایه و درس کتاب را در یک پیام بفرست؛ مثلاً:\n"
                     "چهارم مطالعات اجتماعی")

EXAM_EXPIRED = ("این انتخاب منقضی شده؛ فایل را دوباره بفرست.")

ERROR_TEXT = "خطایی در پردازش رخ داد؛ لطفاً دوباره تلاش کنید."


def _exam_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("✅ ذخیره در دیتابیس آزمون‌ساز",
                              callback_data="exam:yes")],
        [InlineKeyboardButton("فقط استخراج شود",
                              callback_data="exam:no")],
    ])


def _parse_grade_subject(text: str) -> tuple[str, str] | None:
    """«چهارم مطالعات اجتماعی» -> (grade, subject). First word is the
    grade, the rest is the subject; a leading «پایه» is ignored."""
    parts = (text or "").strip().split()
    if parts and parts[0] in ("پایه", "پايه"):
        parts = parts[1:]
    if len(parts) < 2:
        return None
    return parts[0], " ".join(parts[1:])


def _client(context: ContextTypes.DEFAULT_TYPE) -> ExtractorClient:
    return context.bot_data["client"]


def _bot_version() -> str:
    """Short commit this bot process was deployed from.

    Railway injects RAILWAY_GIT_COMMIT_SHA into every deployment from
    the repo; without it (local runs, older deploys) the version is
    "local" — which itself tells the user the marker is not wired.
    """
    return os.environ.get("RAILWAY_GIT_COMMIT_SHA", "local")[:7]


async def _answer(query, text: str | None = None,
                  show_alert: bool = False) -> bool:
    """Answer a callback query, tolerating a stale query id.

    Telegram rejects answer() for a query that is too old (400
    BadRequest). That must never kill the handler — the edit/send that
    follows is the real reply the user is waiting for.
    """
    try:
        await query.answer(text, show_alert=show_alert)
        return True
    except BadRequest as exc:
        logger.warning("callback answer rejected (stale query): %s", exc)
        return False


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    context.user_data.pop("pending", None)
    context.user_data.pop("awaiting_grade_subject", None)
    await update.message.reply_text(
        START_TEXT + f"\n\nنسخهٔ ربات: {_bot_version()}")


async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(HELP_TEXT)


def _ai_settings(context: ContextTypes.DEFAULT_TYPE) -> dict:
    """The user's per-chat AI choices (defaults: interactive on with the
    server default provider, no translation)."""
    return {"interactive": context.user_data.get("interactive", True),
            "ai_provider": context.user_data.get("ai_provider", ""),
            "translate": context.user_data.get("translate", False),
            "translate_lang": context.user_data.get("translate_lang", "fa")}


async def ai_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Choose the AI provider for the interactive book — only among the
    providers configured on the server. The bot never asks for a key
    (a key in chat history would persist)."""
    try:
        providers = await _client(context).get_providers()
    except ExtractorError as exc:
        await update.message.reply_text(f"خطا: {exc}")
        return
    if not providers:
        await update.message.reply_text(
            AI_NONE + f"\n\nنسخهٔ ربات: {_bot_version()}")
        return
    rows = [[InlineKeyboardButton(p["label"],
                                  callback_data=f"ai:{p['id']}")]
            for p in providers]
    rows.append([InlineKeyboardButton("بدون کتاب تعاملی",
                                      callback_data="ai:off")])
    await update.message.reply_text(
        AI_PICK, reply_markup=InlineKeyboardMarkup(rows))


async def on_ai_choice(update: Update,
                       context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await _answer(query)
    choice = query.data.split(":", 1)[1]
    if choice == "off":
        context.user_data["interactive"] = False
        context.user_data["ai_provider"] = ""
        await _safe_edit(query.message, "کتاب تعاملی خاموش شد؛ کتاب به شکل "
                                        "سادهٔ همیشگی ساخته می‌شود.")
        return
    context.user_data["interactive"] = True
    context.user_data["ai_provider"] = choice
    await _safe_edit(query.message,
                     f"هوش مصنوعی کتاب تعاملی انتخاب شد: {choice}")


async def translate_cmd(update: Update,
                        context: ContextTypes.DEFAULT_TYPE) -> None:
    rows = [[InlineKeyboardButton("ترجمه نشود", callback_data="tr:off")]]
    rows += [[InlineKeyboardButton(label, callback_data=f"tr:{code}")]
             for code, label in TRANSLATE_LANGS]
    await update.message.reply_text(
        TRANSLATE_PICK, reply_markup=InlineKeyboardMarkup(rows))


async def on_translate_choice(update: Update,
                              context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await _answer(query)
    choice = query.data.split(":", 1)[1]
    if choice == "off":
        context.user_data["translate"] = False
        await _safe_edit(query.message, "ترجمه خاموش شد.")
        return
    context.user_data["translate"] = True
    context.user_data["translate_lang"] = choice
    label = dict(TRANSLATE_LANGS).get(choice, choice)
    await _safe_edit(query.message, f"ترجمه روشن شد: {label}")


async def on_photo(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(PHOTO_HINT)


async def on_document(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    doc = update.message.document
    filename = doc.file_name or ""
    ext = Path(filename).suffix.lower()
    if ext not in SUPPORTED_EXTS:
        await update.message.reply_text(UNSUPPORTED_TYPE)
        return
    if receive_too_big(doc.file_size):
        await update.message.reply_text(TOO_BIG_RECEIVE)
        return
    # Ask first, extract after: the file is only downloaded once the user
    # has chosen whether it goes into the exam database (default: no).
    context.user_data.pop("awaiting_grade_subject", None)
    context.user_data["pending"] = {
        "kind": "file", "file_id": doc.file_id, "file_name": filename}
    await update.message.reply_text(EXAM_ASK, reply_markup=_exam_keyboard())


async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    text = (update.message.text or "").strip()
    if context.user_data.get("awaiting_grade_subject"):
        parsed = _parse_grade_subject(text)
        if parsed is None:
            await update.message.reply_text(
                "پایه و درس را جدا بفرست؛ مثلاً: چهارم مطالعات اجتماعی")
            return
        grade, subject = parsed
        pending = context.user_data.pop("pending", None)
        context.user_data.pop("awaiting_grade_subject", None)
        if pending is None:
            await update.message.reply_text(NOT_A_FILE)
            return
        status_msg = await update.message.reply_text("در حال دریافت فایل…")
        await _start_pending(update, context, status_msg, pending,
                             save_to_exam=True, grade=grade, subject=subject)
        return
    if is_file_url(text):
        context.user_data.pop("awaiting_grade_subject", None)
        context.user_data["pending"] = {"kind": "url", "url": text}
        await update.message.reply_text(EXAM_ASK,
                                        reply_markup=_exam_keyboard())
    else:
        await update.message.reply_text(NOT_A_FILE)


async def on_exam_choice(update: Update,
                         context: ContextTypes.DEFAULT_TYPE) -> None:
    """Inline yes/no for the exam-database choice (before extraction)."""
    query = update.callback_query
    pending = context.user_data.get("pending")
    if pending is None:
        # Answer exactly once, carrying the alert: a second answer() for
        # the same query id is rejected by Telegram (400 BadRequest) and
        # the handler would die silently for the user.
        if not await _answer(query, EXAM_EXPIRED, show_alert=True):
            # The tap confirmation itself was rejected (stale query):
            # show the notice by editing the message instead, so the
            # user still sees why nothing happened.
            await _safe_edit(query.message, EXAM_EXPIRED)
        return
    await _answer(query)
    if query.data == "exam:yes":
        context.user_data["awaiting_grade_subject"] = True
        await _safe_edit(query.message, ASK_GRADE_SUBJECT)
        return
    # exam:no — extract only; nothing is saved anywhere.
    context.user_data.pop("pending", None)
    await _start_pending(update, context, query.message, pending,
                         save_to_exam=False)


async def _start_pending(update, context, status_msg, pending,
                         save_to_exam: bool = False, grade: str = "",
                         subject: str = "") -> None:
    """Download the pending file (or take its URL) and start extraction."""
    ai = _ai_settings(context)
    try:
        if pending["kind"] == "file":
            tg_file = await context.bot.get_file(pending["file_id"])
            data = bytes(await tg_file.download_as_bytearray())
            job_id = await _client(context).upload_file(
                pending["file_name"], data, save_to_exam, grade, subject,
                interactive=ai["interactive"], ai_provider=ai["ai_provider"],
                translate=ai["translate"],
                translate_lang=ai["translate_lang"])
            filename = pending["file_name"]
        else:
            job_id = await _client(context).extract_url(
                pending["url"], save_to_exam, grade, subject,
                interactive=ai["interactive"], ai_provider=ai["ai_provider"],
                translate=ai["translate"],
                translate_lang=ai["translate_lang"])
            filename = pending["url"].rstrip("/").split("/")[-1] or "file"
    except ExtractorError as exc:
        await _safe_edit(status_msg, f"خطا: {exc}")
        return
    except Exception:  # noqa: BLE001 - Telegram download failure
        logger.exception("file intake failed")
        await _safe_edit(status_msg, "خطا: دریافت فایل ناموفق بود. "
                                     "لطفاً دوباره تلاش کنید.")
        return
    await _run_job(update, context, status_msg, job_id, filename,
                   save_to_exam)


async def _run_job(update, context, status_msg, job_id: str,
                   filename: str, save_to_exam: bool = False) -> None:
    """Poll the job, edit the progress message, then deliver everything."""
    client = _client(context)
    last_pct = -1

    def on_progress(progress: float) -> None:
        nonlocal last_pct
        pct = int(progress * 100)
        if pct != last_pct:
            last_pct = pct
            asyncio.create_task(_safe_edit(
                status_msg, f"در حال استخراج… {to_fa_digits(str(pct))}٪"))

    try:
        status = await client.wait_done(job_id, on_progress=on_progress)
        status = status or {}
        result = await client.get_result(job_id)
    except ExtractorError as exc:
        await _safe_edit(status_msg, f"خطا: {exc}")
        return

    summary = format_summary(result)
    ai_note = format_ai_note(status)
    if ai_note:
        summary += "\n\n" + ai_note
    keyboard = _download_keyboard(client, job_id, save_to_exam)
    await _safe_edit(status_msg, summary, reply_markup=keyboard)
    await _send_outputs(update, context, status_msg, client, job_id,
                        result, filename)
    if (status.get("translation") or {}).get("available"):
        await _send_translated(update, context, client, job_id, filename)
    if save_to_exam:
        await _send_exam_bundle(update, context, client, job_id, filename)


async def _send_translated(update, context, client, job_id,
                           filename: str) -> None:
    """Send the translated full text (404 -> skip silently)."""
    chat = update.effective_chat
    stem = Path(filename).stem or "extracted"
    try:
        data = await client.download_translated(job_id)
    except ExtractorError as exc:
        await chat.send_message(
            f"دانلود ترجمه ناموفق بود: {exc}\n"
            f"از این لینک دانلودش کن: {client.translated_url(job_id)}")
        return
    if data is None:
        return
    if send_too_big(len(data)):
        await chat.send_message(
            "فایل ترجمه بزرگ‌تر از ۵۰ مگابایت است؛ از این لینک دانلودش کن:\n"
            + client.translated_url(job_id))
    else:
        await chat.send_document(document=io.BytesIO(data),
                                 filename=f"{stem}-translated.txt")


async def _send_exam_bundle(update, context, client, job_id,
                            filename: str) -> None:
    """Deliver the per-chapter exam bundle (or its failure reason)."""
    chat = update.effective_chat
    try:
        status = await client.get_status(job_id)
    except ExtractorError:
        return
    exam = (status or {}).get("exam")
    if not exam:
        return
    if exam.get("status") == "error":
        await chat.send_message(
            "بستهٔ آزمون ساخته نشد: " + (exam.get("error") or "نامشخص"))
        return
    if exam.get("status") != "ready":
        return
    stem = Path(filename).stem or "extracted"
    try:
        bundle = await client.download_exam_bundle(job_id)
    except ExtractorError as exc:
        await chat.send_message(
            f"دانلود بستهٔ فصل‌ها ناموفق بود: {exc}\n"
            f"از این لینک دانلودش کن: {client.exam_bundle_url(job_id)}")
        return
    if bundle is None:
        await chat.send_message(
            "بستهٔ فصل‌ها روی سرور پیدا نشد؛ از وب‌اپ دانلودش کن: "
            + client.exam_bundle_url(job_id))
        return
    await chat.send_message(
        f"بستهٔ آزمون آماده شد: {fmt_num(exam.get('chapters', 0))} فصل، "
        f"{fmt_num(exam.get('images', 0))} تصویر واقعی.\n\n"
        "فایل‌های فصل را در پوشهٔ 02_Extracted_Chapters درایو و تصاویر را "
        "در پوشهٔ 03_QuestionImages بگذارید؛ نام هر فصل را با ستون "
        "«chapter» در نقشهٔ دروس مقابله کنید. راهنمای کامل داخل ZIP است.")
    if send_too_big(len(bundle)):
        await chat.send_message(
            "فایل بستهٔ فصل‌ها بزرگ‌تر از ۵۰ مگابایت است و از تلگرام "
            "فرستاده نمی‌شود؛ از این لینک دانلودش کن:\n"
            + client.exam_bundle_url(job_id))
    else:
        await chat.send_document(document=io.BytesIO(bundle),
                                 filename=f"{stem}-exam-bundle.zip")


def _download_keyboard(client: ExtractorClient, job_id: str,
                       save_to_exam: bool = False) -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton("متن کامل (TXT)", callback_data=f"dl:txt:{job_id}"),
         InlineKeyboardButton("ZIP کامل", callback_data=f"dl:zip:{job_id}")],
        [InlineKeyboardButton("Word", callback_data=f"dl:docx:{job_id}"),
         InlineKeyboardButton("مشاهده در وب", url=client.book_url(job_id))],
    ]
    if save_to_exam:
        rows.append([InlineKeyboardButton("بستهٔ فصل‌ها (آزمون‌ساز)",
                                          callback_data=f"dl:exam:{job_id}")])
    return InlineKeyboardMarkup(rows)


async def _send_outputs(update, context, status_msg, client, job_id,
                        result, filename: str) -> None:
    """Send the output files as Telegram documents (50 MB cap each)."""
    stem = Path(filename).stem or "extracted"
    chat = update.effective_chat
    try:
        zip_bytes = await client.download_zip(job_id)
    except ExtractorError as exc:
        await chat.send_message(f"دانلود ZIP ناموفق بود: {exc}\n"
                                f"از این لینک دانلود کن: {client.download_url(job_id)}")
        return
    members = zip_members(zip_bytes)
    names = {"full.txt": f"{stem}-extracted.txt",
             "document.md": f"{stem}-extracted.md",
             "book.html": f"{stem}-book.html",
             "extracted.json": f"{stem}-extracted.json"}
    for member, out_name in names.items():
        data = members.get(member)
        if data is None:
            continue
        if send_too_big(len(data)):
            await chat.send_message(
                f"فایل «{out_name}» بزرگ‌تر از ۵۰ مگابایت است و از تلگرام "
                f"فرستاده نمی‌شود؛ از ZIP یا لینک وب دانلودش کن.")
            continue
        await chat.send_document(document=io.BytesIO(data), filename=out_name)
    # Word output: present only if the endpoint serves it (404 -> skip).
    try:
        docx_bytes = await client.download_docx(job_id)
    except ExtractorError:
        docx_bytes = None
    if docx_bytes is not None:
        if send_too_big(len(docx_bytes)):
            await chat.send_message("فایل Word بزرگ‌تر از ۵۰ مگابایت است؛ "
                                    "از ZIP یا لینک وب دانلودش کن.")
        else:
            await chat.send_document(document=io.BytesIO(docx_bytes),
                                     filename=f"{stem}.docx")
    if send_too_big(len(zip_bytes)):
        await chat.send_message(
            f"فایل ZIP بزرگ‌تر از ۵۰ مگابایت است و از تلگرام فرستاده "
            f"نمی‌شود؛ از این لینک دانلودش کن:\n{client.download_url(job_id)}")
    else:
        await chat.send_document(document=io.BytesIO(zip_bytes),
                                 filename=f"{stem}-extracted.zip")


async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Re-download buttons: dl:<kind>:<job_id>.

    The callback query is answered exactly once: the missing-file
    branches carry the alert as the single answer, and the normal path
    answers plainly just before sending. A second answer() for the same
    query id is rejected by Telegram (400 BadRequest).
    """
    query = update.callback_query
    try:
        _, kind, job_id = query.data.split(":", 2)
    except ValueError:
        await _answer(query)
        return
    client = _client(context)
    chat = update.effective_chat
    try:
        if kind == "exam":
            data = await client.download_exam_bundle(job_id)
            if data is None:
                if not await _answer(
                        query, "بستهٔ فصل‌ها برای این کار موجود نیست.",
                        show_alert=True):
                    await chat.send_message(
                        "بستهٔ فصل‌ها برای این کار موجود نیست.")
                return
            name, label = f"extracted-{job_id}-exam-bundle.zip", "بستهٔ فصل‌ها"
        elif kind == "docx":
            data = await client.download_docx(job_id)
            if data is None:
                if not await _answer(
                        query, "خروجی Word برای این کار موجود نیست.",
                        show_alert=True):
                    await chat.send_message(
                        "خروجی Word برای این کار موجود نیست.")
                return
            name, label = f"extracted-{job_id}.docx", "Word"
        elif kind == "zip":
            data = await client.download_zip(job_id)
            name, label = f"extracted-{job_id}.zip", "ZIP"
        else:  # txt / md / html / json
            zip_bytes = await client.download_zip(job_id)
            members = zip_members(zip_bytes)
            member = {"txt": "full.txt", "md": "document.md",
                      "html": "book.html", "json": "extracted.json"}.get(kind)
            data = members.get(member) if member else None
            if data is None:
                if not await _answer(
                        query, "این فایل برای این کار موجود نیست.",
                        show_alert=True):
                    await chat.send_message(
                        "این فایل برای این کار موجود نیست.")
                return
            name, label = f"extracted-{job_id}.{kind}", kind.upper()
    except ExtractorError as exc:
        await _answer(query)
        await chat.send_message(f"خطا: {exc}")
        return
    await _answer(query)
    if send_too_big(len(data)):
        await chat.send_message(
            f"فایل {label} بزرگ‌تر از ۵۰ مگابایت است؛ از این لینک دانلودش کن:"
            f"\n{client.download_url(job_id)}")
        return
    await chat.send_document(document=io.BytesIO(data), filename=name)


async def _safe_edit(message, text: str, reply_markup=None) -> None:
    try:
        await message.edit_text(text, reply_markup=reply_markup)
    except BadRequest as exc:
        # "Message is not modified" — harmless when progress did not change.
        if "not modified" not in str(exc).lower():
            logger.warning("edit failed: %s", exc)
    except Exception:  # noqa: BLE001 - message deleted etc.
        logger.warning("edit failed", exc_info=True)


async def on_error(update: object,
                   context: ContextTypes.DEFAULT_TYPE) -> None:
    """Log every handler failure and tell the user — never silent again.

    python-telegram-bot routes all handler exceptions here. Without a
    registered error handler the user only sees a dead button; with it
    they get a short Persian notice while the traceback goes to the logs.
    """
    err = getattr(context, "error", None)
    logger.error("bot handler failed: %s", err, exc_info=err)
    chat = None
    if update is not None:
        chat = getattr(update, "effective_chat", None)
    if chat is None:
        return
    try:
        await chat.send_message(ERROR_TEXT)
    except Exception:  # noqa: BLE001 - already failing; don't cascade
        logger.warning("error notice failed", exc_info=True)


def build_application(token: str, base_url: str) -> Application:
    # trust_env=False: some sandboxes export NO_PROXY entries like "[::1]"
    # that httpx's proxy-pattern parser chokes on; the bot talks to the
    # public Telegram + API endpoints directly and needs no env proxy.
    # Both requests must be set: the builder also builds a separate
    # get-updates request that would otherwise use the defaults.
    request = HTTPXRequest(httpx_kwargs={"trust_env": False})
    app = (Application.builder().token(token)
           .request(request)
           .get_updates_request(HTTPXRequest(httpx_kwargs={"trust_env": False}))
           .build())
    app.bot_data["client"] = ExtractorClient(base_url)
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", help_cmd))
    app.add_handler(CommandHandler("ai", ai_cmd))
    app.add_handler(CommandHandler("translate", translate_cmd))
    app.add_handler(MessageHandler(filters.Document.ALL, on_document))
    app.add_handler(MessageHandler(filters.PHOTO, on_photo))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    app.add_handler(CallbackQueryHandler(on_exam_choice, pattern=r"^exam:"))
    app.add_handler(CallbackQueryHandler(on_ai_choice, pattern=r"^ai:"))
    app.add_handler(CallbackQueryHandler(on_translate_choice,
                                         pattern=r"^tr:"))
    app.add_handler(CallbackQueryHandler(on_callback, pattern=r"^dl:"))
    app.add_error_handler(on_error)
    return app


def main() -> None:
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(name)s %(levelname)s %(message)s")
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        raise SystemExit("TELEGRAM_BOT_TOKEN is not set. "
                         "Create a bot with @BotFather and set the variable.")
    base_url = os.environ.get("DOC_EXTRACTOR_URL", DEFAULT_BASE_URL).strip()
    logger.info("Doc Extractor bot starting (api: %s)", base_url)
    build_application(token, base_url).run_polling()


if __name__ == "__main__":
    main()

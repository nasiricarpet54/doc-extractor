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

محدودیت تلگرام: فایل‌های بزرگ‌تر از ۲۰ مگابایت را نمی‌توانم از تلگرام بگیرم — برای آن‌ها لینک دانلود فایل را بفرست (تا ۱۰۰ مگابایت)."""

HELP_TEXT = START_TEXT + """

دستورها:
/start — شروع و راهنما
/help — همین راهنما

فایل‌های پشتیبانی‌شده: PDF ،DOCX ،EPUB ،HTML ،TXT ،MD."""

UNSUPPORTED_TYPE = ("نوع این فایل پشتیبانی نمی‌شود. فقط این‌ها: "
                    "PDF ،DOCX ،EPUB ،HTML ،TXT ،MD.")

TOO_BIG_RECEIVE = ("این فایل بزرگ‌تر از ۲۰ مگابایت است و تلگرام آن را به ربات "
                   "نمی‌رساند. لطفاً لینک دانلود مستقیم همین فایل را بفرست "
                   "(تا ۱۰۰ مگابایت).")

NOT_A_FILE = "لطفاً یک فایل بفرست یا لینک مستقیم فایل را بفرست."

PHOTO_HINT = ("برای استخراج متن عکس، آن را به‌صورت فایل بفرست (در تلگرام: "
              "ارسال به‌صورت File، نه Photo). اگر سند اسکن‌شده است، همان "
              "فایل PDF را بفرست تا صفحاتش OCR شوند.")


def _client(context: ContextTypes.DEFAULT_TYPE) -> ExtractorClient:
    return context.bot_data["client"]


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(START_TEXT)


async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(HELP_TEXT)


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
    # One asyncio task per extraction; the handler returns immediately.
    asyncio.create_task(_extract_document(update, context, doc, filename))


async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    text = (update.message.text or "").strip()
    if is_file_url(text):
        asyncio.create_task(_extract_link(update, context, text))
    else:
        await update.message.reply_text(NOT_A_FILE)


async def _extract_document(update, context, doc, filename: str) -> None:
    status_msg = await update.message.reply_text("در حال دریافت فایل…")
    try:
        tg_file = await doc.get_file()
        data = bytes(await tg_file.download_as_bytearray())
        job_id = await _client(context).upload_file(filename, data)
    except ExtractorError as exc:
        await _safe_edit(status_msg, f"خطا: {exc}")
        return
    except Exception:  # noqa: BLE001 - Telegram download failure
        logger.exception("Telegram file download failed")
        await _safe_edit(status_msg, "خطا: دریافت فایل از تلگرام ناموفق بود. "
                                     "لطفاً دوباره تلاش کنید.")
        return
    await _run_job(update, context, status_msg, job_id, filename)


async def _extract_link(update, context, url: str) -> None:
    status_msg = await update.message.reply_text("در حال دانلود لینک…")
    try:
        job_id = await _client(context).extract_url(url)
    except ExtractorError as exc:
        await _safe_edit(status_msg, f"خطا: {exc}")
        return
    filename = url.rstrip("/").split("/")[-1] or "file"
    await _run_job(update, context, status_msg, job_id, filename)


async def _run_job(update, context, status_msg, job_id: str,
                   filename: str) -> None:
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
        await client.wait_done(job_id, on_progress=on_progress)
        result = await client.get_result(job_id)
    except ExtractorError as exc:
        await _safe_edit(status_msg, f"خطا: {exc}")
        return

    summary = format_summary(result)
    keyboard = _download_keyboard(client, job_id)
    await _safe_edit(status_msg, summary, reply_markup=keyboard)
    await _send_outputs(update, context, status_msg, client, job_id,
                        result, filename)


def _download_keyboard(client: ExtractorClient, job_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("متن کامل (TXT)", callback_data=f"dl:txt:{job_id}"),
         InlineKeyboardButton("ZIP کامل", callback_data=f"dl:zip:{job_id}")],
        [InlineKeyboardButton("Word", callback_data=f"dl:docx:{job_id}"),
         InlineKeyboardButton("مشاهده در وب", url=client.book_url(job_id))],
    ])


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
    """Re-download buttons: dl:<kind>:<job_id>."""
    query = update.callback_query
    await query.answer()
    try:
        _, kind, job_id = query.data.split(":", 2)
    except ValueError:
        return
    client = _client(context)
    chat = update.effective_chat
    try:
        if kind == "docx":
            data = await client.download_docx(job_id)
            if data is None:
                await query.answer("خروجی Word برای این کار موجود نیست.",
                                   show_alert=True)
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
                await query.answer("این فایل برای این کار موجود نیست.",
                                   show_alert=True)
                return
            name, label = f"extracted-{job_id}.{kind}", kind.upper()
    except ExtractorError as exc:
        await chat.send_message(f"خطا: {exc}")
        return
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
    app.add_handler(MessageHandler(filters.Document.ALL, on_document))
    app.add_handler(MessageHandler(filters.PHOTO, on_photo))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    app.add_handler(CallbackQueryHandler(on_callback, pattern=r"^dl:"))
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

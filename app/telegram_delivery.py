"""Send extraction outputs to the user's Telegram chat (send-only).

The web service NEVER polls Telegram: a second poller is the known
"phantom instance" bug (two instances with the same token swallow each
other's updates). This module only makes outbound Bot API calls
(sendDocument / sendMessage) over plain HTTPS with httpx — sending
cannot create a phantom instance.

Configuration (env vars, read at call time):
    TELEGRAM_BOT_TOKEN — the bot token (same token as the bot service)
    TELEGRAM_CHAT_ID   — the numeric chat id to deliver to
    DOC_EXTRACTOR_PUBLIC_URL — base URL for the download-link fallback
        (defaults to the Railway production URL)

File set (mirrors the Telegram bot's _send_outputs / _send_exam_bundle
in app/bot.py, same order and names):
    full.txt, document.md, book.html, extracted.json, document.docx,
    output.zip (the full ZIP), translated.txt (when present),
    exam-bundle.zip (only when save_to_exam and the bundle is ready).

Telegram's send cap is 50 MB per file: a bigger file is NOT sent;
instead a message with its download link is sent. Nothing here ever
raises into the extraction flow: every failure is logged and the
delivery summary is returned — the job stays "done" regardless.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path

import httpx

from app.bot_client import DEFAULT_BASE_URL, TELEGRAM_SEND_LIMIT

logger = logging.getLogger(__name__)

TELEGRAM_API = "https://api.telegram.org"

# Indirection for tests: monkeypatch telegram_delivery._http_post.
_http_post = httpx.post


def telegram_configured() -> bool:
    """True only when both the bot token and the chat id are set."""
    return bool(os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
                and os.environ.get("TELEGRAM_CHAT_ID", "").strip())


def _public_base_url() -> str:
    return (os.environ.get("DOC_EXTRACTOR_PUBLIC_URL", "").strip()
            or DEFAULT_BASE_URL)


def _api_post(token: str, method: str, data: dict,
              files: dict | None = None) -> bool:
    """One Bot API call. Returns True only on {"ok": true}; any
    transport or API failure returns False (never raises)."""
    url = f"{TELEGRAM_API}/bot{token}/{method}"
    try:
        resp = _http_post(url, data=data, files=files,
                          timeout=300 if files else 30)
        payload = resp.json()
        return bool(isinstance(payload, dict) and payload.get("ok"))
    except Exception:  # noqa: BLE001 - any failure is a delivery miss
        logger.exception("telegram %s failed", method)
        return False


def _send_message(token: str, chat_id: str, text: str) -> bool:
    return _api_post(token, "sendMessage",
                     {"chat_id": chat_id, "text": text})


def _send_document(token: str, chat_id: str, path: Path,
                   filename: str) -> bool:
    """Stream the file to Telegram (no full read into memory)."""
    try:
        with open(path, "rb") as fh:
            return _api_post(token, "sendDocument",
                             {"chat_id": chat_id},
                             files={"document": (filename, fh)})
    except OSError:
        logger.exception("telegram: cannot read %s", path)
        return False


def deliver_job_outputs(job_dir: Path, job_id: str, filename: str,
                        job: dict) -> dict:
    """Send a finished job's outputs to the configured Telegram chat.

    Returns a summary {"sent": [...], "linked": [...], "failed": [...],
    "delivered": bool, "reason": str}. Never raises.
    """
    summary: dict = {"sent": [], "linked": [], "failed": [],
                     "delivered": False, "reason": ""}
    try:
        token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
        chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
        if not token or not chat_id:
            summary["reason"] = "not_configured"
            return summary
        job_dir = Path(job_dir)
        stem = Path(filename).stem or "extracted"
        base = _public_base_url()

        _send_message(token, chat_id,
                      f"استخراج «{filename}» تمام شد — فایل‌ها:")

        # (job-dir file, telegram filename, download-link endpoint)
        # extracted.json / document.md have no direct endpoint, so
        # their fallback link is the full ZIP download.
        outputs = [
            ("full.txt", f"{stem}-extracted.txt", "full.txt"),
            ("document.md", f"{stem}-extracted.md", "download"),
            ("book.html", f"{stem}-book.html", "book.html"),
            ("extracted.json", f"{stem}-extracted.json", "download"),
            ("document.docx", f"{stem}.docx", "document.docx"),
            ("output.zip", f"{stem}-extracted.zip", "download"),
        ]
        if (job_dir / "translated.txt").exists():
            outputs.append(("translated.txt", f"{stem}-translated.txt",
                            "translated.txt"))

        exam = job.get("exam") or {}
        exam_ready = bool(job.get("save_to_exam")) \
            and exam.get("status") == "ready" \
            and (job_dir / "exam-bundle.zip").exists()
        if exam_ready:
            _send_message(
                token, chat_id,
                f"بستهٔ آزمون آماده شد: {exam.get('chapters', 0)} فصل، "
                f"{exam.get('images', 0)} تصویر واقعی.\n\n"
                "فایل‌های فصل را در پوشهٔ 02_Extracted_Chapters درایو و "
                "تصاویر را در پوشهٔ 03_QuestionImages بگذارید؛ نام هر فصل "
                "را با ستون «chapter» در نقشهٔ دروس مقابله کنید. راهنمای "
                "کامل داخل ZIP است.")
            outputs.append(("exam-bundle.zip", f"{stem}-exam-bundle.zip",
                            "exam-bundle"))

        for disk_name, tg_name, endpoint in outputs:
            path = job_dir / disk_name
            if not path.exists():
                logger.warning("telegram: %s missing for job %s",
                               disk_name, job_id)
                continue
            if path.stat().st_size > TELEGRAM_SEND_LIMIT:
                url = f"{base}/api/jobs/{job_id}/{endpoint}"
                ok = _send_message(
                    token, chat_id,
                    f"فایل «{tg_name}» بزرگ‌تر از ۵۰ مگابایت است و از "
                    f"تلگرام فرستاده نمی‌شود؛ از این لینک دانلودش کن:\n{url}")
                (summary["linked"] if ok else summary["failed"]).append(tg_name)
                continue
            ok = _send_document(token, chat_id, path, tg_name)
            (summary["sent"] if ok else summary["failed"]).append(tg_name)

        summary["delivered"] = bool(summary["sent"] or summary["linked"])
        summary["reason"] = "ok" if summary["delivered"] else "all_failed"
        return summary
    except Exception:  # noqa: BLE001 - delivery must never raise
        logger.exception("telegram delivery failed for job %s", job_id)
        summary["reason"] = "error"
        return summary

"""Thin async client for the Doc Extractor web API + Persian formatting.

The Telegram bot is only a client over the web API — it never duplicates
extraction logic. All calls go to the same endpoints the web panel uses:

    POST /api/extract            (multipart file) -> {"job_id": ...}
    POST /api/extract-url        (JSON {"url": ...}) -> {"job_id": ...}
    GET  /api/jobs/{id}          -> {"status", "progress", "error", ...}
    GET  /api/jobs/{id}/result   -> full extraction JSON
    GET  /api/jobs/{id}/download -> ZIP (JSON, TXT, MD, book.html, CSVs, images)
    GET  /api/jobs/{id}/document.docx -> Word output (may not exist yet: 404)

Telegram limits (Bot API):
    receive (getFile) 20 MB per file, send 50 MB per file.
"""

from __future__ import annotations

import asyncio
import io
import zipfile

import httpx

DEFAULT_BASE_URL = "https://doc-extractor-production-0f5208f4.up.railway.app"

TELEGRAM_RECEIVE_LIMIT = 20 * 1024 * 1024  # Bot API getFile cap
TELEGRAM_SEND_LIMIT = 50 * 1024 * 1024     # Bot API send cap

SUPPORTED_EXTS = {".pdf", ".docx", ".epub", ".html", ".htm", ".txt", ".md"}

# Files the bot sends as separate Telegram documents (taken from the ZIP).
ZIP_TEXT_FILES = ("full.txt", "document.md", "book.html", "extracted.json")

_FA_DIGITS = "۰۱۲۳۴۵۶۷۸۹"
_AR_DIGITS = "٠١٢٣٤٥٦٧٨٩"
_THOUSANDS_SEP = "٬"  # U+066C Arabic thousands separator


def to_fa_digits(text: str) -> str:
    """Convert Latin and Arabic-Indic digits to Persian digits."""
    out = []
    for ch in text:
        if "0" <= ch <= "9":
            out.append(_FA_DIGITS[ord(ch) - ord("0")])
        elif ch in _AR_DIGITS:
            out.append(_FA_DIGITS[_AR_DIGITS.index(ch)])
        else:
            out.append(ch)
    return "".join(out)


def fmt_num(n: int) -> str:
    """Format an int with Persian digits and ٬ thousands separators."""
    grouped = f"{int(n):,}".replace(",", _THOUSANDS_SEP)
    return to_fa_digits(grouped)


def is_file_url(text: str) -> bool:
    """True if the message text is an http(s) URL (the API accepts only those)."""
    t = (text or "").strip()
    return t.startswith("http://") or t.startswith("https://")


def receive_too_big(file_size: int | None) -> bool:
    """True if Telegram cannot deliver this file to the bot (> 20 MB)."""
    return file_size is not None and file_size > TELEGRAM_RECEIVE_LIMIT


def send_too_big(size: int) -> bool:
    """True if a file is too big to send back through Telegram (> 50 MB)."""
    return size > TELEGRAM_SEND_LIMIT


class ExtractorError(Exception):
    """An API error, already phrased for the user (Persian where available)."""


class ExtractorClient:
    """Async client for the Doc Extractor web API."""

    def __init__(self, base_url: str = DEFAULT_BASE_URL,
                 timeout: float = 300.0):
        self.base_url = base_url.rstrip("/")
        # trust_env=False: the sandbox sets NO_PROXY entries like "[::1]"
        # that httpx's proxy-pattern parser chokes on; the bot calls the
        # public API directly and needs no env proxy anyway.
        self._client = httpx.AsyncClient(base_url=self.base_url,
                                         timeout=timeout, trust_env=False)

    async def close(self) -> None:
        await self._client.aclose()

    async def __aenter__(self) -> "ExtractorClient":
        return self

    async def __aexit__(self, *exc) -> None:
        await self.close()

    # -- submission ------------------------------------------------------
    async def upload_file(self, filename: str, data: bytes,
                          save_to_exam: bool = False, grade: str = "",
                          subject: str = "", interactive: bool = True,
                          ai_provider: str = "", translate: bool = False,
                          translate_lang: str = "fa") -> str:
        """POST /api/extract -> job_id. Raises ExtractorError on failure."""
        try:
            resp = await self._client.post(
                "/api/extract",
                files={"file": (filename, data)},
                data={"save_to_exam": "true" if save_to_exam else "false",
                      "grade": grade, "subject": subject,
                      "interactive": "true" if interactive else "false",
                      "ai_provider": ai_provider,
                      "translate": "true" if translate else "false",
                      "translate_lang": translate_lang},
            )
        except httpx.HTTPError as exc:
            raise ExtractorError("ارتباط با سرور استخراج برقرار نشد. "
                                 "لطفاً چند دقیقهٔ دیگر دوباره تلاش کنید.") from exc
        if resp.status_code != 200:
            raise ExtractorError(_api_error(resp))
        return resp.json()["job_id"]

    async def extract_url(self, url: str, save_to_exam: bool = False,
                          grade: str = "", subject: str = "",
                          interactive: bool = True, ai_provider: str = "",
                          translate: bool = False,
                          translate_lang: str = "fa") -> str:
        """POST /api/extract-url -> job_id. Raises ExtractorError on failure."""
        try:
            resp = await self._client.post(
                "/api/extract-url",
                json={"url": url, "save_to_exam": save_to_exam,
                      "grade": grade, "subject": subject,
                      "interactive": interactive, "ai_provider": ai_provider,
                      "translate": translate,
                      "translate_lang": translate_lang})
        except httpx.HTTPError as exc:
            raise ExtractorError("ارتباط با سرور استخراج برقرار نشد. "
                                 "لطفاً چند دقیقهٔ دیگر دوباره تلاش کنید.") from exc
        if resp.status_code != 200:
            raise ExtractorError(_api_error(resp))
        return resp.json()["job_id"]

    async def get_providers(self) -> list[dict]:
        """Server-configured AI providers (id + label only, no keys).
        The bot offers these in /ai — it never asks for a key."""
        try:
            resp = await self._client.get("/api/ai-providers")
        except httpx.HTTPError as exc:
            raise ExtractorError("ارتباط با سرور استخراج برقرار نشد.") from exc
        if resp.status_code != 200:
            raise ExtractorError(_api_error(resp))
        body = resp.json()
        return [p for p in body.get("providers", [])
                if p.get("id") != "custom"]

    # -- polling ---------------------------------------------------------
    async def get_status(self, job_id: str) -> dict:
        try:
            resp = await self._client.get(f"/api/jobs/{job_id}")
        except httpx.HTTPError as exc:
            raise ExtractorError("ارتباط با سرور استخراج برقرار نشد.") from exc
        if resp.status_code == 404:
            raise ExtractorError("این کار دیگر روی سرور نیست (منقضی شده). "
                                 "لطفاً فایل را دوباره بفرستید.")
        if resp.status_code != 200:
            raise ExtractorError(_api_error(resp))
        return resp.json()

    async def wait_done(self, job_id: str, on_progress=None,
                        poll_interval: float = 2.0,
                        timeout: float = 1800.0) -> dict:
        """Poll until the job is done. Returns the final status dict.

        on_progress(progress: float) is called on every poll. Raises
        ExtractorError if the job fails or the wait times out.
        """
        deadline = asyncio.get_event_loop().time() + timeout
        while True:
            status = await self.get_status(job_id)
            if on_progress is not None:
                on_progress(float(status.get("progress") or 0.0))
            if status["status"] == "done":
                return status
            if status["status"] == "error":
                raise ExtractorError(status.get("error") or
                                     "استخراج ناموفق بود.")
            if asyncio.get_event_loop().time() > deadline:
                raise ExtractorError("استخراج بیش از حد طول کشید. "
                                     "لطفاً دوباره تلاش کنید.")
            await asyncio.sleep(poll_interval)

    # -- results ---------------------------------------------------------
    async def get_result(self, job_id: str) -> dict:
        try:
            resp = await self._client.get(f"/api/jobs/{job_id}/result")
        except httpx.HTTPError as exc:
            raise ExtractorError("ارتباط با سرور استخراج برقرار نشد.") from exc
        if resp.status_code == 404:
            raise ExtractorError("این کار دیگر روی سرور نیست (منقضی شده).")
        if resp.status_code != 200:
            raise ExtractorError(_api_error(resp))
        return resp.json()

    async def download_zip(self, job_id: str) -> bytes:
        try:
            resp = await self._client.get(f"/api/jobs/{job_id}/download")
        except httpx.HTTPError as exc:
            raise ExtractorError("ارتباط با سرور استخراج برقرار نشد.") from exc
        if resp.status_code == 404:
            raise ExtractorError("این کار دیگر روی سرور نیست (منقضی شده).")
        if resp.status_code != 200:
            raise ExtractorError(_api_error(resp))
        return resp.content

    async def download_docx(self, job_id: str) -> bytes | None:
        """Word output. Returns None (404) when the endpoint has no docx —
        the Word output is built by a parallel change and may not be live
        yet; callers must skip it gracefully instead of failing."""
        try:
            resp = await self._client.get(f"/api/jobs/{job_id}/document.docx")
        except httpx.HTTPError as exc:
            raise ExtractorError("ارتباط با سرور استخراج برقرار نشد.") from exc
        if resp.status_code == 404:
            return None
        if resp.status_code != 200:
            raise ExtractorError(_api_error(resp))
        return resp.content

    async def download_translated(self, job_id: str) -> bytes | None:
        """The translated full text. Returns None (404) when the job was
        not translated — callers skip it gracefully."""
        try:
            resp = await self._client.get(
                f"/api/jobs/{job_id}/translated.txt")
        except httpx.HTTPError as exc:
            raise ExtractorError("ارتباط با سرور استخراج برقرار نشد.") from exc
        if resp.status_code == 404:
            return None
        if resp.status_code != 200:
            raise ExtractorError(_api_error(resp))
        return resp.content

    async def download_exam_bundle(self, job_id: str) -> bytes | None:
        """The per-chapter exam bundle ZIP. Returns None (404) when the job
        was not saved for the exam system or the book could not be split."""
        try:
            resp = await self._client.get(f"/api/jobs/{job_id}/exam-bundle")
        except httpx.HTTPError as exc:
            raise ExtractorError("ارتباط با سرور استخراج برقرار نشد.") from exc
        if resp.status_code == 404:
            return None
        if resp.status_code != 200:
            raise ExtractorError(_api_error(resp))
        return resp.content

    # -- links -----------------------------------------------------------
    def book_url(self, job_id: str) -> str:
        return f"{self.base_url}/api/jobs/{job_id}/book.html"

    def download_url(self, job_id: str) -> str:
        return f"{self.base_url}/api/jobs/{job_id}/download"

    def translated_url(self, job_id: str) -> str:
        return f"{self.base_url}/api/jobs/{job_id}/translated.txt"

    def exam_bundle_url(self, job_id: str) -> str:
        return f"{self.base_url}/api/jobs/{job_id}/exam-bundle"


def _api_error(resp: httpx.Response) -> str:
    """Best-effort Persian error text from an API failure response."""
    try:
        detail = resp.json().get("detail", "")
    except Exception:  # noqa: BLE001 - non-JSON error body
        detail = resp.text.strip()
    if detail:
        return str(detail)
    return f"خطای سرور (کد {resp.status_code})."


def zip_members(zip_bytes: bytes) -> dict[str, bytes]:
    """Pull the sendable text files out of a downloaded ZIP (in memory)."""
    out: dict[str, bytes] = {}
    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
        for name in zf.namelist():
            if name in ZIP_TEXT_FILES:
                out[name] = zf.read(name)
    return out


def format_summary(result: dict) -> str:
    """Persian one-screen summary of an extraction result."""
    stats = result.get("stats") or {}
    filename = result.get("filename", "")
    lines = [f"استخراج «{filename}» کامل شد.", "",
             f"• صفحه‌ها: {fmt_num(stats.get('pages', 0))}",
             f"• کلمه‌ها: {fmt_num(stats.get('words', 0))}",
             f"• تصویرها: {fmt_num(stats.get('images', 0))}",
             f"• جدول‌ها: {fmt_num(stats.get('tables', 0))}",
             "",
             "فایل‌ها را همین‌جا می‌فرستم؛ از دکمه‌های زیر هم می‌توانی "
             "دوباره دانلود کنی."]
    return "\n".join(lines)


def format_ai_note(status: dict) -> str:
    """One or two Persian lines about the interactive layer of a finished
    job (concepts count, translation availability). Empty when the job
    produced no interactive extras."""
    ai = (status or {}).get("ai") or {}
    tr = (status or {}).get("translation") or {}
    parts: list[str] = []
    if ai.get("concepts"):
        parts.append(
            f"کتاب تعاملی ساخته شد: {fmt_num(ai['concepts'])} مفهوم در "
            f"{fmt_num(ai.get('chapters', 0))} فصل — در صفحهٔ کتاب، روی "
            "واژه‌های طلایی بزن تا توضیح سادهٔ هر مفهوم را ببینی.")
    if tr.get("available"):
        parts.append("ترجمهٔ متن هم آماده است و همراه فایل‌ها می‌آید.")
    return "\n".join(parts)

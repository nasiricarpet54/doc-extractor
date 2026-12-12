"""Doc Extractor — Persian-first document extraction web app.

FastAPI + Uvicorn. Upload PDF / DOCX / EPUB / HTML / TXT / MD, get the full
text (exact, all languages), all images, tables and charts as faithful
structured data (JSON + ZIP with full.txt, document.md, tables/*.csv,
images/*). Scanned PDF pages are OCR'd (Tesseract, fas+eng).

Limits: 100 MB upload, 2000 pages/file. Jobs live on disk under
JOBS_DIR (one folder per job: input file, extracted.json, book.html,
full.txt, document.md, document.docx, tables/*.csv, images/*, plus a
job.json with the job's status). On startup the jobs registry is
rebuilt from those folders, so a job created before a restart still
answers its status and download afterwards. Jobs are auto-deleted
after 2 hours. No DB, no auth (public demo).

Exam save (opt-in, per file, default off): with save_to_exam the job
also builds exam-bundle.zip — the book split into per-lesson chapter
files named «{grade} {subject} {lesson}.txt» plus the lessons' real
images and an image manifest — ready to drop into the exam system's
Google Drive folders (02_Extracted_Chapters / 03_QuestionImages).
Without it, nothing is saved anywhere: extract, download, delete.
"""

from __future__ import annotations

import asyncio
import csv
import json
import logging
import os
import re
import shutil
import threading
import time
import urllib.parse
import uuid
import zipfile
from pathlib import Path

from fastapi import BackgroundTasks, FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from app.ai_generate import (LANG_NAMES, generate_concepts,
                             generate_key_points, translate_book)
from app.ai_provider import (AIProviderError, complete,
                             configured_providers, default_provider,
                             delete_saved_key, list_all_providers,
                             list_providers, parse_providers_list,
                             provider_from_spec, resolve_provider, save_key,
                             short_reason)
from app.concepts import split_chapters
from app.exam_bundle import ExamBundleError, build_exam_bundle
from app.exam_questions import (ExamQuestionsError, _answer_batch,
                                _explain_batch, _proofread_batch,
                                build_exam_questions,
                                descriptive_to_mcq, parse_key_text,
                                wrap_image_to_pdf)
from app.excel_questions import (ExcelQuestionsError,
                                 parse_excel_questions)
from app.inbook_questions import detect_inbook_questions
from app.extract import SUPPORTED, extract_file
from app.extract.ketab import normalize_engine
from app.fetch_url import (UrlFetchError, _resolve_public_ips,
                             _validate_url, fetch_url_to_file)
from app.render_book import write_book_html
from app.render_docx import write_document_docx
from app.telegram_delivery import (deliver_job_outputs,
                                   telegram_configured)

BASE_DIR = Path(__file__).resolve().parent.parent
JOBS_DIR = Path(os.environ.get("DOC_EXTRACTOR_JOBS_DIR", BASE_DIR / "jobs"))
JOBS_DIR.mkdir(parents=True, exist_ok=True)

MAX_BYTES = 100 * 1024 * 1024
JOB_TTL_SECONDS = 2 * 60 * 60
# Standalone image uploads for exam questions (a photo of the exam):
# wrapped into a one-page PDF so the normal PDF/OCR path can read them.
IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp"}
# extractions run one at a time by default: a full book already takes
# most of a 1 GB container, and two at once would OOM it.
MAX_WORKERS = max(1, int(os.environ.get("DOC_EXTRACTOR_MAX_WORKERS", "1")))
_extraction_semaphore = threading.BoundedSemaphore(MAX_WORKERS)

# Total wall-clock budget for the whole interactive AI phase
# (concepts + key points + translation) of one extraction. A slow
# provider (e.g. a free-tier model taking ~20s per chapter call)
# can delay the book, never block it: when the budget passes, no
# NEW chapter call starts and the book finishes with whatever the
# AI produced so far (ai_status records the partial result).
INTERACTIVE_AI_BUDGET_SECONDS = 300.0

from contextlib import asynccontextmanager


@asynccontextmanager
async def lifespan(app: FastAPI):
    _rehydrate_jobs()
    async def cleaner():
        while True:
            await asyncio.sleep(600)
            now = time.time()
            with jobs_lock:
                stale = [jid for jid, j in jobs.items()
                         if now - j["created_at"] > JOB_TTL_SECONDS
                         and j["status"] not in ("queued", "processing")]
                for jid in stale:
                    jobs.pop(jid, None)
                    shutil.rmtree(_job_dir(jid), ignore_errors=True)
    task = asyncio.create_task(cleaner())
    yield
    task.cancel()


app = FastAPI(title="Doc Extractor", version="1.0.0", lifespan=lifespan)

logger = logging.getLogger("doc_extractor")

jobs: dict[str, dict] = {}
jobs_lock = threading.Lock()


def _job_dir(job_id: str) -> Path:
    return JOBS_DIR / job_id


def _save_job_meta(job_id: str) -> None:
    """Persist a job's status to job.json (the disk is the source of
    truth; the in-memory dict is only a cache)."""
    job = jobs.get(job_id)
    if not job:
        return
    meta = {k: v for k, v in job.items() if k != "result"}
    try:
        _job_dir(job_id).mkdir(parents=True, exist_ok=True)
        (_job_dir(job_id) / "job.json").write_text(
            json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass


def _rehydrate_job(job_id: str) -> dict | None:
    """Rebuild one job's registry entry from its folder on disk.

    A folder with extracted.json is a finished job (status "done").
    A folder without it was interrupted by a restart: it becomes
    "error" with a clear Persian message instead of vanishing.
    Returns the entry, or None when the folder holds no job at all.
    """
    d = _job_dir(job_id)
    if not d.is_dir():
        return None
    meta: dict = {}
    meta_path = d / "job.json"
    if meta_path.exists():
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except Exception:
            meta = {}
    if (d / "extracted.json").exists():
        entry = {"job_id": job_id,
                 "filename": meta.get("filename", "document"),
                 "status": "done", "progress": 1.0,
                 "created_at": meta.get("created_at", d.stat().st_mtime)}
        if meta.get("error"):
            entry["error"] = meta["error"]
    elif meta.get("filename"):
        entry = {"job_id": job_id, "filename": meta["filename"],
                 "status": "error", "progress": meta.get("progress", 0.0),
                 "created_at": meta.get("created_at", d.stat().st_mtime),
                 "error": "استخراج ناتمام ماند (سرور راه‌اندازی مجدد شد) — "
                          "لطفاً فایل را دوباره بارگذاری کنید."}
    else:
        return None
    # exam-save choice survives a restart like the rest of the job meta
    for key in ("save_to_exam", "grade", "subject", "exam",
                "interactive", "ai_provider", "translate", "translate_lang",
                "ai", "translation"):
        if key in meta:
            entry[key] = meta[key]
    with jobs_lock:
        jobs[job_id] = entry
    _save_job_meta(job_id)
    return entry


def _rehydrate_jobs() -> int:
    """Rebuild the whole jobs registry from JOBS_DIR (startup).

    Returns how many jobs were restored.
    """
    if not JOBS_DIR.is_dir():
        return 0
    count = 0
    for d in sorted(JOBS_DIR.iterdir()):
        if d.is_dir() and _rehydrate_job(d.name):
            count += 1
    return count


def _get_job(job_id: str) -> dict | None:
    """A job's registry entry, rehydrating it from disk when the
    in-memory dict does not have it (e.g. after a restart)."""
    with jobs_lock:
        job = jobs.get(job_id)
    if job is not None:
        return job
    return _rehydrate_job(job_id)


def _set(job_id: str, **kw):
    persist = False
    with jobs_lock:
        if job_id in jobs:
            jobs[job_id].update(kw)
            # persist status changes (not per-page progress): the disk
            # copy is what a restart rebuilds the registry from
            persist = "status" in kw or "error" in kw
    if persist:
        _save_job_meta(job_id)


def _progress(job_id: str, scale: float = 1.0):
    # ``scale`` maps the extraction phase onto the first part of the
    # job's progress bar; the interactive phase reports 0.5-0.9
    # afterwards (a bare extract_file reports 1.0 only at the end,
    # which would otherwise jump the bar to full before the AI phase).
    def cb(done: int, total: int):
        _set(job_id, progress=round(done / max(1, total) * scale, 4))
    return cb


def _write_outputs(job_id: str, result: dict,
                   concepts: dict | None = None,
                   translation: dict | None = None,
                   chapters: list[dict] | None = None,
                   key_points: dict | None = None) -> None:
    """Write extracted.json, full.txt, document.md, book.html,
    document.docx, tables/*.csv — plus concepts.json, keypoints.json
    and translated.txt when the interactive layer produced them."""
    d = _job_dir(job_id)
    (d / "extracted.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    write_book_html(result, d, concepts=concepts, translation=translation,
                    chapters=chapters)
    write_document_docx(result, d)
    if concepts:
        (d / "concepts.json").write_text(
            json.dumps(concepts, ensure_ascii=False, indent=2),
            encoding="utf-8")
    if key_points:
        (d / "keypoints.json").write_text(
            json.dumps(key_points, ensure_ascii=False, indent=2),
            encoding="utf-8")
    if translation:
        parts: list[str] = []
        pages = {int(k): v for k, v in (translation.get("pages") or {}).items()}
        for pno in sorted(pages):
            parts.append(f"\n===== Page {pno} =====\n")
            parts.append(str(pages[pno]) + "\n")
        (d / "translated.txt").write_text("\n".join(parts),
                                           encoding="utf-8")

    txt_parts: list[str] = []
    md_parts: list[str] = []
    tables_dir = d / "tables"
    tables_dir.mkdir(exist_ok=True)
    table_no = 0
    for page in result["pages"]:
        txt_parts.append(f"\n===== Page {page['page']} =====\n")
        md_parts.append(f"\n## Page {page['page']}\n")
        for b in page["blocks"]:
            t = b.get("type")
            if t == "heading":
                txt_parts.append(b["text"] + "\n")
                md_parts.append("#" * b.get("level", 1) + " " + b["text"] + "\n")
            elif t == "text":
                txt_parts.append(b["text"] + "\n")
                md_parts.append(b["text"] + "\n")
            elif t == "table":
                table_no += 1
                rows = b["rows"]
                with open(tables_dir / f"page{page['page']}_table{table_no}.csv",
                          "w", newline="", encoding="utf-8") as fh:
                    csv.writer(fh).writerows(rows)
                txt_parts.append("\n".join(" | ".join(r) for r in rows) + "\n")
                if rows:
                    md_parts.append("| " + " | ".join(rows[0]) + " |\n")
                    md_parts.append("| " + " | ".join("---" for _ in rows[0]) + " |\n")
                    for r in rows[1:]:
                        md_parts.append("| " + " | ".join(r) + " |\n")
            elif t == "image":
                img_id = b.get("image_id")
                if img_id:
                    fname = next((im["filename"] for im in result["images"]
                                  if im["id"] == img_id), None)
                    if fname:
                        md_parts.append(f"\n![{img_id}](images/{fname})\n")
                        txt_parts.append(f"[image: {img_id}]\n")
                elif b.get("src"):
                    md_parts.append(f"\n![image]({b['src']})\n")
    (d / "full.txt").write_text("\n".join(txt_parts), encoding="utf-8")
    title = "# " + result["filename"] + "\n"
    (d / "document.md").write_text(title + "\n".join(md_parts), encoding="utf-8")


def _build_zip(job_id: str) -> Path:
    """Build (or rebuild) the job's ZIP on disk once, so a download
    streams a file instead of holding ~60 MB in memory."""
    d = _job_dir(job_id)
    zpath = d / "output.zip"
    with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED) as zf:
        for name in ("extracted.json", "full.txt", "document.md",
                     "book.html", "document.docx", "translated.txt"):
            p = d / name
            if p.exists():
                zf.write(p, name)
        for f in sorted((d / "tables").glob("*.csv")):
            zf.write(f, "tables/" + f.name)
        for f in sorted((d / "images").glob("*")):
            zf.write(f, "images/" + f.name)
    return zpath


def _resolve_job_provider(job: dict, custom_provider: dict | None,
                          preset_api_key: str | None,
                          ai_providers: list | None):
    """Resolve the AI provider(s) for one job.

    A parsed ``ai_providers`` list (the Mini App Worker sends one with
    every call) wins: it is used as-is, in order, with failover. An
    empty/missing list falls back to the old per-job choice
    (``ai_provider`` + one-off custom/preset key, else the server
    default). Returns one Provider, a list of Providers, or None.
    The list itself is never stored on the job (it holds keys) — it
    only travels as a background-task argument."""
    if ai_providers:
        return list(ai_providers)
    try:
        return resolve_provider(job.get("ai_provider") or "",
                                custom_provider, api_key=preset_api_key)
    except AIProviderError:
        return None


def _provider_label(provider_or_list) -> str | None:
    """Short id for the ai summary: one id, or the tried ids joined."""
    if provider_or_list is None:
        return None
    if isinstance(provider_or_list, list):
        return ",".join(p.id for p in provider_or_list)
    return provider_or_list.id


def _run_extraction(job_id: str, filename: str, input_path: Path,
                    custom_provider: dict | None = None,
                    preset_api_key: str | None = None,
                    ai_providers: list | None = None,
                    ocr_engine: str = "tesseract"):
    # one extraction at a time (see MAX_WORKERS): a full book already
    # takes most of a 1 GB container, and two at once would OOM it.
    # The result itself is NOT kept in memory — it lives in
    # extracted.json on disk and job_result reads it from there.
    # custom_provider (a one-off custom AI key) and preset_api_key (a
    # one-off key for a preset provider, typed into the web panel)
    # arrive here as plain background-task arguments only: they are
    # never written to the job dict, job.json, or any log.
    with _extraction_semaphore:
        try:
            _set(job_id, status="processing", progress=0.0)
            out_dir = _job_dir(job_id)
            result = extract_file(input_path, out_dir,
                                  _progress(job_id, scale=0.5),
                                  ocr_engine=normalize_engine(ocr_engine))
            _set(job_id, progress=0.5)
            # extractors name the result after the saved input file ("input.pdf");
            # show the real file name instead.
            result["filename"] = filename
            # Chapters always (deterministic, no AI): the reader TOC and
            # the in-book question attribution both need them, and the
            # Mini App stores them from the job result. Never fails the
            # extraction — an un-splittable book just gets one chapter.
            try:
                chapters = split_chapters(result)
            except Exception:  # noqa: BLE001
                logger.exception("chapter split failed for job %s", job_id)
                chapters = []
            result["chapters"] = chapters
            # Search index always (deterministic, no AI): the Mini App
            # reader search reads it from the job result. Never fails
            # the extraction — a book with no text yields an empty index.
            try:
                from app.search_index import build_search_index

                result["search"] = build_search_index(result)
            except Exception:  # noqa: BLE001
                logger.exception("search index failed for job %s", job_id)
                result["search"] = {"pages": [], "index": {}}
            # --- interactive layer (best effort: any failure here only
            # drops the interactive extras, never the extraction) ---
            # Each AI step records its own status in result["ai_status"]
            # ("ok" / "skipped: ..." / "failed: ..." / "empty: ...") so
            # a missing key or a failed call is VISIBLE (the /concepts
            # and /keypoints endpoints answer 503 with the reason)
            # instead of silently producing nothing — and nothing here
            # ever invents content: the Mini App falls back to verbatim
            # sentences from the book text when the AI step is missing.
            concepts = None
            translation = None
            key_points = None
            ai_summary = None
            translation_summary = None
            ai_status: dict[str, str] = {}
            job = _get_job(job_id) or {}
            # One wall-clock budget for the whole interactive phase
            # (concepts + key points + translation). A slow provider
            # stops starting NEW chapter calls when it passes; the
            # book then finishes with whatever was produced so far
            # instead of polling "processing" for tens of minutes.
            ai_deadline = time.monotonic() + INTERACTIVE_AI_BUDGET_SECONDS
            if job.get("interactive", True):
                provider_or_list = _resolve_job_provider(
                    job, custom_provider, preset_api_key, ai_providers)
                if provider_or_list is None:
                    # resolve_provider returns None (no raise) when the
                    # choice cannot be satisfied — e.g. no key
                    # configured and none supplied.
                    ai_status = {
                        "concepts": "skipped: no AI provider is configured for this job",
                        "key_points": "skipped: no AI provider is configured for this job",
                    }
                else:
                    provider = provider_or_list
                    try:
                        concepts = generate_concepts(
                            provider, result, chapters,
                            deadline=ai_deadline, call_timeout=60.0)
                        ai_status["concepts"] = (
                            "ok" if (concepts or {}).get("concepts")
                            else "empty: the model produced no valid concepts")
                    except Exception:  # noqa: BLE001
                        logger.exception(
                            "interactive generation failed for job %s",
                            job_id)
                        concepts = None
                        ai_status["concepts"] = (
                            "failed: concept generation raised an error "
                            "(see the server log)")
                    _set(job_id, progress=0.7)
                    if time.monotonic() > ai_deadline:
                        done_ch = len((concepts or {}).get("by_chapter") or [])
                        if 0 < done_ch < len(chapters or []):
                            ai_status["concepts"] = (
                                f"partial: time budget — {done_ch} of "
                                f"{len(chapters or [])} chapters")
                    try:
                        key_points = generate_key_points(
                            provider, result, chapters,
                            deadline=ai_deadline, call_timeout=60.0)
                        ai_status["key_points"] = (
                            "ok" if (key_points or {}).get("chapters")
                            else "empty: the model produced no valid key points")
                    except Exception:  # noqa: BLE001
                        logger.exception(
                            "key-point generation failed for job %s",
                            job_id)
                        key_points = None
                        ai_status["key_points"] = (
                            "failed: key-point generation raised an error "
                            "(see the server log)")
                    _set(job_id, progress=0.85)
                    if time.monotonic() > ai_deadline:
                        done_ch = len((key_points or {}).get("chapters") or [])
                        if 0 < done_ch < len(chapters or []):
                            ai_status["key_points"] = (
                                f"partial: time budget — {done_ch} of "
                                f"{len(chapters or [])} chapters")
                    if job.get("translate"):
                        lang = job.get("translate_lang") or "fa"
                        if lang not in LANG_NAMES:
                            lang = "fa"
                        try:
                            translation = translate_book(
                                provider, result, chapters, lang,
                                deadline=ai_deadline, call_timeout=60.0)
                        except Exception:  # noqa: BLE001
                            logger.exception(
                                "translation failed for job %s", job_id)
                            translation = None
                        translation_summary = {
                            "available": bool(translation),
                            "lang": (translation or {}).get("lang"),
                        }
                    # Only when at least one AI step produced something:
                    # a total failure keeps ai=None (the plain-book
                    # contract) while ai_status still records why.
                    if (concepts or {}).get("concepts") or (key_points or {}).get("chapters"):
                        ai_summary = {
                            "concepts": len((concepts or {}).get("concepts") or {}),
                            "key_points": len((key_points or {}).get("chapters") or []),
                            "chapters": len(chapters or []),
                            "provider": _provider_label(provider_or_list),
                        }
            if ai_status:
                result["ai_status"] = ai_status
            _write_outputs(job_id, result, concepts=concepts,
                           translation=translation, chapters=chapters,
                           key_points=key_points)
            _build_zip(job_id)
            job = _get_job(job_id) or {}
            if job.get("save_to_exam"):
                # Exam bundle failure must not fail the extraction itself:
                # the user still gets every normal output, plus a clear
                # Persian reason why no chapter bundle was produced.
                try:
                    exam = build_exam_bundle(
                        out_dir, result, job.get("grade", ""),
                        job.get("subject", ""))
                except ExamBundleError as exc:
                    exam = {"status": "error", "error": str(exc)}
                except Exception:  # noqa: BLE001
                    logger.exception("exam bundle failed for job %s", job_id)
                    exam = {"status": "error",
                            "error": "ساخت بستهٔ آزمون ناموفق بود؛ استخراج "
                                     "کامل است و می‌توانید دوباره تلاش کنید."}
                _set(job_id, exam=exam)
            # --- exam questions (Mini App Phase 2) ---
            # The question step runs on the extraction result when the
            # job was started with an exam_questions spec. Its failure
            # must not fail the extraction itself: the user still gets
            # every normal output, plus a clear reason.
            job = _get_job(job_id) or {}
            spec = job.get("exam_questions_spec")
            if spec:
                _run_exam_questions_step(job_id, result, spec,
                                         custom_provider, preset_api_key,
                                         job, ai_providers)
            _set(job_id, status="done", progress=1.0,
                 ai=ai_summary, translation=translation_summary)
        except Exception as exc:  # noqa: BLE001
            _set(job_id, status="error", error=str(exc))
    # --- Telegram delivery (web/API extractions) ---
    # Best effort and send-only: the finished files go to the user's
    # Telegram chat. It runs AFTER the semaphore is released, so a slow
    # upload never blocks the next extraction, and it can never fail
    # the job (status stays "done" whatever happens here).
    try:
        job = _get_job(job_id) or {}
        if job.get("status") == "done" and job.get("send_to_telegram", True):
            deliver_job_outputs(_job_dir(job_id), job_id, filename, job)
    except Exception:  # noqa: BLE001
        logger.exception("telegram delivery failed for job %s", job_id)


def _run_exam_questions_step(job_id: str, result: dict, spec: dict,
                             custom_provider: dict | None,
                             preset_api_key: str | None,
                             job: dict | None = None,
                             ai_providers: list | None = None) -> None:
    """Build exam-questions.json from an extraction ``result``.

    Writes the file into the job dir and records a summary on the job
    (``exam_questions``). Never raises: a failure becomes an error
    summary, never a failed extraction. When every AI provider fails,
    the summary's ``error`` carries the Persian all-fail reason naming
    the providers tried (not a generic fallback) so the Mini App panel
    can show it.
    """
    job = job if job is not None else (_get_job(job_id) or {})
    try:
        provider_or_list = _resolve_job_provider(
            job, custom_provider, preset_api_key, ai_providers)
        # Hidden keys (underline/bold/color) need the source PDF's
        # geometry: the fresh upload's input.pdf, or the source
        # job's when reusing an extracted book. Passed on a spec
        # copy so the persisted spec never carries a local path.
        spec = dict(spec)
        src_dir = _job_dir(spec["source_job_id"]) \
            if spec.get("source_job_id") else _job_dir(job_id)
        if (src_dir / "input.pdf").exists():
            spec["_source_pdf_path"] = str(src_dir / "input.pdf")
        payload = build_exam_questions(result, spec, provider_or_list)
        payload["source"]["job_id"] = job_id
        if spec.get("source_job_id"):
            payload["source"]["source_job_id"] = spec["source_job_id"]
        (_job_dir(job_id) / "exam-questions.json").write_text(
            json.dumps(payload, ensure_ascii=False, indent=2),
            encoding="utf-8")
        _set(job_id, exam_questions={
            "status": "done", "mode": payload["mode"],
            "accepted": payload["counts"]["accepted"],
            "rejected": payload["counts"]["rejected"],
            "without_explanation":
                payload["counts"].get("without_explanation", 0),
            "counts": payload["counts"],
            "errors": [r.get("error", "") for r in payload["rejected"]][:5]})
    except ExamQuestionsError as exc:
        _set(job_id, exam_questions={"status": "error", "error": str(exc)})
    except AIProviderError as exc:
        # an all-provider failure raised out of the question build:
        # keep the Persian reason naming the providers tried.
        _set(job_id, exam_questions={"status": "error", "error": str(exc)})
    except Exception:  # noqa: BLE001
        logger.exception("exam questions failed for job %s", job_id)
        _set(job_id, exam_questions={
            "status": "error",
            "error": "ساخت سؤال ناموفق بود؛ استخراج کامل است و می‌توانید "
                     "دوباره تلاش کنید."})


def _run_exam_questions_only(job_id: str, source_job_id: str, spec: dict,
                             custom_provider: dict | None = None,
                             preset_api_key: str | None = None,
                             ai_providers: list | None = None):
    """Question job over an ALREADY-extracted job (the book path): no
    re-extraction, just load the source job's extracted.json and run
    the question step on it. Runs as its own background task."""
    _set(job_id, status="processing", progress=0.0)
    src = _job_dir(source_job_id) / "extracted.json"
    if not src.exists():
        _set(job_id, status="error",
             error="کارِ منبع (کتاب) یافت نشد یا هنوز تمام نشده است.")
        return
    try:
        result = json.loads(src.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        _set(job_id, status="error", error=f"خواندن نتیجهٔ کتاب ناموفق بود: {exc}")
        return
    _run_exam_questions_step(job_id, result, spec,
                             custom_provider, preset_api_key,
                             ai_providers=ai_providers)
    job = _get_job(job_id) or {}
    summary = job.get("exam_questions") or {}
    if summary.get("status") == "done":
        _set(job_id, status="done", progress=1.0)
    else:
        _set(job_id, status="error",
             error=summary.get("error") or "ساخت سؤال ناموفق بود.")


def _run_excel_questions_only(job_id: str, filename: str,
                              input_path: Path, spec: dict,
                              ai_provider: str = "",
                              custom_provider: dict | None = None,
                              preset_api_key: str | None = None,
                              ai_providers: list | None = None) -> None:
    """Question job over an .xlsx question bank (Mini App Phase 2.3):
    no extraction, just parse the workbook rows into exam-questions.json
    and record a summary on the job (``exam_questions``). Never raises:
    a failure becomes an error summary, never a failed job. Difficulty
    cells that are empty or unknown are classified by ONE batched AI
    call (grounded in the question text only); when AI is unavailable
    the row keeps «medium» and a visible warning is recorded."""
    _set(job_id, status="processing", progress=0.0)
    try:
        data = input_path.read_bytes()
    except Exception as exc:  # noqa: BLE001
        _set(job_id, status="error",
             error=f"خواندن فایل اکسل ناموفق بود: {exc}")
        return
    try:
        job = _get_job(job_id) or {}
        provider_or_list = _resolve_job_provider(
            {"ai_provider": ai_provider}, custom_provider, preset_api_key,
            ai_providers)
        result = parse_excel_questions(
            data, filename,
            defaults={"grade": spec.get("grade") or "",
                      "subject": spec.get("subject") or "",
                      "chapter": spec.get("chapter") or ""},
            provider=provider_or_list)
    except ExcelQuestionsError as exc:
        _set(job_id, status="error", error=str(exc))
        return
    except Exception as exc:  # noqa: BLE001
        logger.exception("excel question parse failed for job %s", job_id)
        _set(job_id, status="error", error=f"خواندن اکسل ناموفق بود: {exc}")
        return
    out = _job_dir(job_id) / "exam-questions.json"
    out.write_text(json.dumps(result, ensure_ascii=False, indent=2),
                   encoding="utf-8")
    counts = result.get("counts") or {}
    _set(job_id, status="done", progress=1.0,
         exam_questions={"status": "done",
                         "mode": "excel",
                         "accepted": counts.get("accepted", 0),
                         "rejected": counts.get("rejected", 0),
                         "warnings": len(result.get("warnings") or [])})


def _run_inbook_only(job_id: str, source_job_id: str, spec: dict,
                     custom_provider: dict | None = None,
                     preset_api_key: str | None = None,
                     ai_providers: list | None = None):
    """In-book question job over an ALREADY-extracted job (the book
    path): load the source job's extracted.json and run the detector
    on it. Writes inbook-questions.json and records a summary on the
    job (``inbook_questions``). Never raises: a failure becomes an
    error summary, never a failed job."""
    _set(job_id, status="processing", progress=0.0)
    src = _job_dir(source_job_id) / "extracted.json"
    if not src.exists():
        _set(job_id, status="error",
             error="کارِ منبع (کتاب) یافت نشد یا هنوز تمام نشده است.")
        return
    try:
        result = json.loads(src.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        _set(job_id, status="error", error=f"خواندن نتیجهٔ کتاب ناموفق بود: {exc}")
        return
    job = _get_job(job_id) or {}
    try:
        provider_or_list = _resolve_job_provider(
            job, custom_provider, preset_api_key, ai_providers)
        payload = detect_inbook_questions(
            result, spec.get("grade") or "", spec.get("subject") or "",
            provider_or_list)
        payload["source"]["job_id"] = source_job_id
        (_job_dir(job_id) / "inbook-questions.json").write_text(
            json.dumps(payload, ensure_ascii=False, indent=2),
            encoding="utf-8")
        _set(job_id, inbook_questions={
            "status": "done", "mode": payload["mode"],
            "accepted": payload["counts"]["accepted"],
            "rejected": payload["counts"]["rejected"],
            "errors": [r.get("error", "") for r in payload["rejected"]][:5]})
    except ValueError as exc:
        _set(job_id, inbook_questions={"status": "error", "error": str(exc)})
    except (AIProviderError, ExamQuestionsError) as exc:
        # an all-provider failure raised out of the detector: keep the
        # Persian reason naming the providers tried.
        _set(job_id, inbook_questions={"status": "error", "error": str(exc)})
    except Exception:  # noqa: BLE001
        logger.exception("in-book questions failed for job %s", job_id)
        _set(job_id, inbook_questions={
            "status": "error",
            "error": "تشخیص سؤال‌های داخل کتاب ناموفق بود؛ استخراج کتاب "
                     "کامل است و می‌توانید دوباره تلاش کنید."})
    job = _get_job(job_id) or {}
    summary = job.get("inbook_questions") or {}
    if summary.get("status") == "done":
        _set(job_id, status="done", progress=1.0)
    else:
        _set(job_id, status="error",
             error=summary.get("error") or "تشخیص سؤال ناموفق بود.")


@app.post("/api/inbook-questions")
async def inbook_questions_endpoint(background_tasks: BackgroundTasks,
                                    source_job_id: str = Form(""),
                                    grade: str = Form(""),
                                    subject: str = Form(""),
                                    ai_provider: str = Form(""),
                                    ai_api_key: str = Form(""),
                                    ai_custom_base_url: str = Form(""),
                                    ai_custom_api_key: str = Form(""),
                                    ai_custom_model: str = Form(""),
                                    ai_providers: str = Form(""),
                                    send_to_telegram: bool = Form(False)):
    """Mini App Phase 2.1 — detect the questions printed inside an
    already-converted book (``source_job_id``): end-of-chapter
    exercises, numbered lists and four-choice items, with the correct
    answer from the book's own key when it has one (else AI-derived
    from the book text) and an explanation from the book text or AI.
    Every accepted row is PENDING_REVIEW in the Mini App — this
    endpoint never activates anything. Returns ``{"job_id": ...}``;
    poll ``/api/jobs/{id}`` (the ``inbook_questions`` summary) and
    fetch ``/api/jobs/{id}/inbook-questions`` when done.

    ``ai_providers`` (optional, JSON list of {id, type, api_key,
    base_url, model}) is tried in order with automatic failover; it
    wins over ``ai_provider``/``ai_api_key``/``ai_custom_*``. The keys
    in it live only in memory for this job — never stored or logged.
    """
    source_job_id = source_job_id.strip()
    if not source_job_id:
        raise HTTPException(400, "source_job_id (the converted book's job) is required")
    if not grade.strip() or not subject.strip():
        raise HTTPException(400, "grade and subject are required")
    src = _get_job(source_job_id)
    if not src and not (_job_dir(source_job_id) / "extracted.json").exists():
        raise HTTPException(404, "کارِ منبع (کتاب) یافت نشد.")
    custom_provider = None
    preset_api_key = None
    if ai_provider.strip() == "custom" and ai_custom_base_url.strip() \
            and ai_custom_api_key.strip() and ai_custom_model.strip():
        custom_provider = {"base_url": ai_custom_base_url.strip(),
                           "api_key": ai_custom_api_key.strip(),
                           "model": ai_custom_model.strip()}
    elif ai_api_key.strip():
        preset_api_key = ai_api_key.strip()
    providers = parse_providers_list(ai_providers)
    spec = {"grade": grade.strip(), "subject": subject.strip()}
    job_id = uuid.uuid4().hex[:12]
    d = _job_dir(job_id)
    d.mkdir(parents=True, exist_ok=True)
    with jobs_lock:
        jobs[job_id] = {"job_id": job_id, "filename": "",
                        "status": "queued", "progress": 0.0,
                        "created_at": time.time(),
                        "save_to_exam": False,
                        "grade": grade.strip(), "subject": subject.strip(),
                        "interactive": False,
                        "ai_provider": ai_provider.strip(),
                        "translate": False, "translate_lang": "fa",
                        "send_to_telegram": send_to_telegram,
                        "exam_questions_spec": None}
    _save_job_meta(job_id)
    background_tasks.add_task(_run_inbook_only, job_id, source_job_id,
                              spec, custom_provider, preset_api_key,
                              providers)
    return {"job_id": job_id}


def _start_job(filename: str, input_path: Path,
               background_tasks: BackgroundTasks,
               save_to_exam: bool = False, grade: str = "",
               subject: str = "",
               interactive: bool = True, ai_provider: str = "",
               translate: bool = False, translate_lang: str = "fa",
               custom_provider: dict | None = None,
               preset_api_key: str | None = None,
               ai_providers: list | None = None,
               send_to_telegram: bool = True,
               exam_questions_spec: dict | None = None,
               ocr_engine: str = "tesseract") -> str:
    """Create a job for an already-saved input file and start extraction.

    The job id is the input file's parent directory name, so the caller
    creates the job dir first and saves the input inside it.
    ``custom_provider`` (a one-off custom AI key) and ``preset_api_key``
    (a one-off key for a preset provider) are passed through to the
    background task only — never stored in the job dict or job.json.
    ``ai_providers`` (a parsed provider list, keys inside) travels the
    same way: background-task argument only, never stored or logged.
    ``exam_questions_spec`` (Mini App Phase 2) makes the job also build
    exam-questions.json from the extraction result.
    """
    job_id = input_path.parent.name
    with jobs_lock:
        jobs[job_id] = {"job_id": job_id, "filename": filename,
                        "status": "queued", "progress": 0.0,
                        "created_at": time.time(),
                        "save_to_exam": save_to_exam,
                        "grade": grade, "subject": subject,
                        "interactive": interactive,
                        "ai_provider": ai_provider,
                        "translate": translate,
                        "translate_lang": translate_lang,
                        "send_to_telegram": send_to_telegram,
                        "exam_questions_spec": exam_questions_spec,
                        "ocr_engine": normalize_engine(ocr_engine)}
    _save_job_meta(job_id)
    background_tasks.add_task(_run_extraction, job_id, filename, input_path,
                              custom_provider, preset_api_key, ai_providers,
                              normalize_engine(ocr_engine))
    return job_id


class UrlRequest(BaseModel):
    url: str
    save_to_exam: bool = False
    grade: str = ""
    subject: str = ""
    interactive: bool = True
    ai_provider: str = ""
    ai_api_key: str = ""
    ai_custom_base_url: str = ""
    ai_custom_api_key: str = ""
    ai_custom_model: str = ""
    ai_providers: str = ""
    translate: bool = False
    translate_lang: str = "fa"
    send_to_telegram: bool = True
    ocr_engine: str = "tesseract"
    # Phase 0.17.1 (Azmoonyar "download from link"): when exam_mode is
    # "generate" or "extract", the downloaded document also runs the
    # exam-questions step (same spec as /api/exam-questions) and the
    # job carries exam-questions.json — the Mini App imports it
    # exactly like a file upload. Empty exam_mode = plain extraction.
    exam_mode: str = ""
    exam_count: int = 8
    exam_chapter: str = ""
    exam_chapter_filter: str = ""
    exam_difficulty: str = ""
    exam_key_text: str = ""


class ValidateUrlRequest(BaseModel):
    url: str


def _require_exam_fields(save_to_exam: bool, grade: str, subject: str):
    """Saving into the exam database needs grade + subject (they name the
    chapter files); refuse early instead of extracting first."""
    if save_to_exam and (not grade.strip() or not subject.strip()):
        raise HTTPException(400, "برای ذخیره در آزمون‌ساز، پایه و درس را "
                                 "وارد کنید.")


@app.post("/api/extract")
async def extract_endpoint(background_tasks: BackgroundTasks,
                           file: UploadFile = File(...),
                           save_to_exam: bool = Form(False),
                           grade: str = Form(""),
                           subject: str = Form(""),
                           interactive: bool = Form(True),
                           ai_provider: str = Form(""),
                           ai_api_key: str = Form(""),
                           ai_custom_base_url: str = Form(""),
                           ai_custom_api_key: str = Form(""),
                           ai_custom_model: str = Form(""),
                           ai_providers: str = Form(""),
                           translate: bool = Form(False),
                           translate_lang: str = Form("fa"),
                           send_to_telegram: bool = Form(True),
                           ocr_engine: str = Form("tesseract")):
    ext = Path(file.filename or "").suffix.lower()
    if ext not in SUPPORTED and ext not in IMAGE_EXTS:
        raise HTTPException(400, f"Unsupported file type: {ext or '(none)'} — "
                                 f"supported: {', '.join(sorted(SUPPORTED) + sorted(IMAGE_EXTS))}")
    _require_exam_fields(save_to_exam, grade, subject)
    data = await file.read()
    if len(data) > MAX_BYTES:
        raise HTTPException(413, "File is larger than 100 MB")
    job_id = uuid.uuid4().hex[:12]
    d = _job_dir(job_id)
    d.mkdir(parents=True, exist_ok=True)
    if ext in IMAGE_EXTS:
        # A photo of a book page (Phase 2.3: image-page books): wrap it
        # into a one-page PDF so the normal PDF/OCR path can read it.
        input_path = d / "input.pdf"
        try:
            wrap_image_to_pdf(data, input_path)
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(400, f"could not read the image: {exc}")
    else:
        input_path = d / ("input" + ext)
        input_path.write_bytes(data)
    # a one-off AI key for this extraction only: in-memory, never
    # stored, never logged — a custom provider's key, or a preset
    # provider's key typed into the web panel
    custom_provider = None
    preset_api_key = None
    if ai_provider.strip() == "custom" and ai_custom_base_url.strip() \
            and ai_custom_api_key.strip() and ai_custom_model.strip():
        custom_provider = {"base_url": ai_custom_base_url.strip(),
                           "api_key": ai_custom_api_key.strip(),
                           "model": ai_custom_model.strip()}
    elif ai_api_key.strip():
        preset_api_key = ai_api_key.strip()
    # a provider list (Mini App Worker): tried in order with failover;
    # wins over the single-provider fields above. Keys live only in
    # memory for this job — never stored in the job dict or job.json.
    providers = parse_providers_list(ai_providers)
    if translate_lang not in LANG_NAMES:
        translate_lang = "fa"
    _start_job(file.filename, input_path, background_tasks,
               save_to_exam, grade.strip(), subject.strip(),
               interactive=interactive, ai_provider=ai_provider.strip(),
               translate=translate, translate_lang=translate_lang,
               custom_provider=custom_provider,
               preset_api_key=preset_api_key,
               ai_providers=providers,
               send_to_telegram=send_to_telegram,
               ocr_engine=ocr_engine)
    return {"job_id": job_id}


@app.post("/api/exam-questions")
async def exam_questions_endpoint(background_tasks: BackgroundTasks,
                                  file: UploadFile = File(None),
                                  source_job_id: str = Form(""),
                                  mode: str = Form("generate"),
                                  grade: str = Form(""),
                                  subject: str = Form(""),
                                  chapter: str = Form(""),
                                  chapter_filter: str = Form(""),
                                  count: int = Form(8),
                                  difficulty: str = Form(""),
                                  key_text: str = Form(""),
                                  key_file: UploadFile = File(None),
                                  ai_provider: str = Form(""),
                                  ai_api_key: str = Form(""),
                                  ai_custom_base_url: str = Form(""),
                                  ai_custom_api_key: str = Form(""),
                                  ai_custom_model: str = Form(""),
                                  ai_providers: str = Form(""),
                                  send_to_telegram: bool = Form(False)):
    """Mini App Phase 2 — make four-choice questions, three paths:

    * ``mode=generate`` + a file (text/PDF/image): generate MCQs from the
      file's own text (QuestionGenerator v5 rules, TVTO difficulty mix).
    * ``mode=extract`` + a file (PDF/Word/text/image): parse the
      already-designed questions out of it; the correct answer comes
      ONLY from an answer key (``key_text`` or ``key_file``), and the
      explanation from the source or from AI as a best effort — dead AI
      (or no provider at all) never fails the job: the rows are
      accepted with an empty explanation (``counts.without_explanation``)
      and the job finishes ``done``. Rows without a correct answer are
      rejected, never inserted.
    * ``mode=generate`` + a file: AI is the point, so explanations stay
      strictly required — an all-provider failure fails the job with
      the Persian all-fail reason.
    * ``source_job_id`` (no file): generate/extract from an already
      extracted job — the book path: an uploaded book's extracted text
      is reused, per chapter (``chapter_filter``), with no re-extraction.

    Every question carries grade, subject, chapter, difficulty and the
    correct answer; generate-mode rows also carry an explanation, while
    extract-mode rows may carry an empty one (see ``counts`` /
    ``without_explanation`` and the payload's ``mode`` — the Mini App
    picks its import validation from it). Rows missing a correct answer
    are rejected (see ``exam-questions.json``), never inserted.
    Everything is born PENDING_REVIEW in the Mini App — this endpoint
    never activates.
    Returns ``{"job_id": ...}``; poll ``/api/jobs/{id}`` (the
    ``exam_questions`` summary) and fetch
    ``/api/jobs/{id}/exam-questions`` when done.
    """
    mode = (mode or "generate").strip().lower()
    if mode not in ("generate", "extract", "excel"):
        raise HTTPException(400, "mode must be generate or extract")
    count = max(1, min(int(count or 8), 40))
    key_map = parse_key_text(key_text or "")
    if key_file is not None and key_file.filename:
        raw_key = (await key_file.read()).decode("utf-8", errors="ignore")
        key_map.update(parse_key_text(raw_key))
    spec = {"mode": mode, "grade": grade.strip(),
            "subject": subject.strip(), "chapter": chapter.strip(),
            "chapter_filter": chapter_filter.strip(), "count": count,
            "difficulty": difficulty.strip().lower(),
            "key_text": key_text or "", "key": key_map,
            "source_job_id": source_job_id.strip() or None}
    custom_provider = None
    preset_api_key = None
    if ai_provider.strip() == "custom" and ai_custom_base_url.strip() \
            and ai_custom_api_key.strip() and ai_custom_model.strip():
        custom_provider = {"base_url": ai_custom_base_url.strip(),
                           "api_key": ai_custom_api_key.strip(),
                           "model": ai_custom_model.strip()}
    elif ai_api_key.strip():
        preset_api_key = ai_api_key.strip()
    # a provider list (Mini App Worker): tried in order with failover;
    # wins over the single-provider fields above. Keys live only in
    # memory for this job — never stored in the job dict or job.json.
    providers = parse_providers_list(ai_providers)

    source_job_id = source_job_id.strip()
    if source_job_id:
        src = _get_job(source_job_id)
        if not src and not (_job_dir(source_job_id) / "extracted.json").exists():
            raise HTTPException(404, "کارِ منبع (کتاب) یافت نشد.")
        job_id = uuid.uuid4().hex[:12]
        d = _job_dir(job_id)
        d.mkdir(parents=True, exist_ok=True)
        with jobs_lock:
            jobs[job_id] = {"job_id": job_id, "filename": "",
                            "status": "queued", "progress": 0.0,
                            "created_at": time.time(),
                            "save_to_exam": False,
                            "grade": grade.strip(), "subject": subject.strip(),
                            "interactive": False,
                            "ai_provider": ai_provider.strip(),
                            "translate": False, "translate_lang": "fa",
                            "send_to_telegram": send_to_telegram,
                            "exam_questions_spec": spec}
        _save_job_meta(job_id)
        background_tasks.add_task(_run_exam_questions_only, job_id,
                                  source_job_id, spec, custom_provider,
                                  preset_api_key, providers)
        return {"job_id": job_id}

    if file is None or not file.filename:
        raise HTTPException(400, "either a file or source_job_id is required")
    ext = Path(file.filename or "").suffix.lower()
    if ext not in SUPPORTED and ext not in IMAGE_EXTS:
        raise HTTPException(
            400, f"Unsupported file type: {ext or '(none)'} — supported: "
                 f"{', '.join(sorted(SUPPORTED) + sorted(IMAGE_EXTS))}")
    data = await file.read()
    if len(data) > MAX_BYTES:
        raise HTTPException(413, "File is larger than 100 MB")
    if ext == ".xlsx":
        # An Excel question bank (Mini App Phase 2.3): parse the rows
        # directly — no extraction step, no AI question generation.
        # The old binary .xls is NOT supported: openpyxl cannot read
        # it; re-save the file as .xlsx.
        job_id = uuid.uuid4().hex[:12]
        d = _job_dir(job_id)
        d.mkdir(parents=True, exist_ok=True)
        input_path = d / "input.xlsx"
        input_path.write_bytes(data)
        with jobs_lock:
            jobs[job_id] = {"job_id": job_id, "filename": file.filename,
                            "status": "queued", "progress": 0.0,
                            "created_at": time.time(),
                            "save_to_exam": False,
                            "grade": grade.strip(), "subject": subject.strip(),
                            "interactive": False,
                            "ai_provider": ai_provider.strip(),
                            "translate": False, "translate_lang": "fa",
                            "send_to_telegram": False,
                            "exam_questions_spec": spec}
        _save_job_meta(job_id)
        background_tasks.add_task(_run_excel_questions_only, job_id,
                                  file.filename, input_path, spec,
                                  ai_provider.strip(), custom_provider,
                                  preset_api_key, providers)
        return {"job_id": job_id}
    job_id = uuid.uuid4().hex[:12]
    d = _job_dir(job_id)
    d.mkdir(parents=True, exist_ok=True)
    if ext in IMAGE_EXTS:
        # A photo of the exam: wrap it into a one-page PDF so the normal
        # PDF/OCR path (Tesseract fas+eng+ara) can read it.
        input_path = d / "input.pdf"
        try:
            wrap_image_to_pdf(data, input_path)
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(400, f"could not read the image: {exc}")
    else:
        input_path = d / ("input" + ext)
        input_path.write_bytes(data)
    # Exam-question jobs skip the interactive layer (no concepts needed)
    # and Telegram delivery (the Mini App pulls the result itself).
    _start_job(file.filename, input_path, background_tasks,
               interactive=False, ai_provider=ai_provider.strip(),
               custom_provider=custom_provider,
               preset_api_key=preset_api_key,
               ai_providers=providers,
               send_to_telegram=send_to_telegram,
               exam_questions_spec=spec)
    return {"job_id": job_id}


def _run_url_extraction(job_id: str, url: str,
                        custom_provider: dict | None = None,
                        preset_api_key: str | None = None,
                        ai_providers: list | None = None,
                        ocr_engine: str = "tesseract"):
    """Download a link in the background, then run the normal extraction.

    The endpoint returns the job id immediately, so a slow host
    (chap.sch.ir serves ~60 KB/s) can take as long as it needs: the
    download is bounded only by DOWNLOAD_TIMEOUT, never by the
    request/proxy timeout. A download failure becomes the job's error
    status — the panel and the bot both poll for it."""
    d = _job_dir(job_id)
    try:
        downloaded, filename = fetch_url_to_file(url, d)
    except UrlFetchError as exc:
        _set(job_id, status="error", error=str(exc))
        try:
            (d / "download.bin").unlink(missing_ok=True)
        except OSError:
            pass
        return
    ext = Path(filename).suffix.lower()
    if ext not in SUPPORTED:
        _set(job_id, status="error",
             error="نوع فایل این لینک پشتیبانی نمی‌شود — فقط این‌ها: "
                   "PDF ،DOCX ،EPUB ،HTML ،TXT ،MD.")
        return
    input_path = d / ("input" + ext)
    downloaded.replace(input_path)
    _set(job_id, filename=filename)
    _run_extraction(job_id, filename, input_path,
                    custom_provider, preset_api_key, ai_providers,
                    normalize_engine(ocr_engine))


def _create_url_job(url: str, background_tasks: BackgroundTasks,
                    save_to_exam: bool, grade: str, subject: str,
                    interactive: bool, ai_provider: str,
                    translate: bool, translate_lang: str,
                    custom_provider: dict | None,
                    preset_api_key: str | None,
                    ai_providers: list | None = None,
                    send_to_telegram: bool = True,
                    exam_questions_spec: dict | None = None,
                    ocr_engine: str = "tesseract") -> str:
    """Create a link job (status "downloading") and start its download.

    Mirrors _start_job's registry entry; the filename is a placeholder
    from the URL until the download names the real file. When an
    exam_questions_spec is given, the extraction step also builds
    exam-questions.json from the downloaded document (same as a file
    upload with that spec)."""
    job_id = uuid.uuid4().hex[:12]
    d = _job_dir(job_id)
    d.mkdir(parents=True, exist_ok=True)
    filename = urllib.parse.unquote(
        urllib.parse.urlparse(url).path.rstrip("/").split("/")[-1]) or "link"
    with jobs_lock:
        jobs[job_id] = {"job_id": job_id, "filename": filename,
                        "status": "downloading", "progress": 0.0,
                        "created_at": time.time(),
                        "save_to_exam": save_to_exam,
                        "grade": grade, "subject": subject,
                        "interactive": interactive,
                        "ai_provider": ai_provider,
                        "translate": translate,
                        "translate_lang": translate_lang,
                        "send_to_telegram": send_to_telegram,
                        "exam_questions_spec": exam_questions_spec,
                        "ocr_engine": normalize_engine(ocr_engine)}
    _save_job_meta(job_id)
    background_tasks.add_task(_run_url_extraction, job_id, url,
                              custom_provider, preset_api_key, ai_providers,
                              normalize_engine(ocr_engine))
    return job_id


@app.post("/api/extract-url")
async def extract_url_endpoint(payload: UrlRequest,
                               background_tasks: BackgroundTasks):
    """Extract a document from a link (same pipeline and job flow as upload).

    Only fast validation happens here (URL shape + DNS and public-IP
    check); the download itself runs in a background task and the job
    id is returned immediately, so a slow host cannot time the request
    out. The panel and the bot poll the job status ("downloading"
    while the file arrives, "error" with a Persian reason if it fails).
    """
    _require_exam_fields(payload.save_to_exam, payload.grade,
                         payload.subject)
    try:
        parsed = _validate_url(payload.url)
        await asyncio.to_thread(_resolve_public_ips, parsed.hostname)
    except UrlFetchError as exc:
        raise HTTPException(400, str(exc)) from None
    if payload.translate_lang not in LANG_NAMES:
        payload.translate_lang = "fa"
    # Phase 0.17.1 — an exam-questions spec rides on the link job
    # (same fields as /api/exam-questions): the downloaded document
    # also builds exam-questions.json, so the Mini App imports a link
    # exactly like a file upload. .xlsx has no extraction step, so it
    # is not covered here — the Mini App downloads it itself.
    exam_spec = None
    exam_mode = (payload.exam_mode or "").strip().lower()
    if exam_mode:
        if exam_mode not in ("generate", "extract"):
            raise HTTPException(400, "exam_mode must be generate or extract")
        key_map = parse_key_text(payload.exam_key_text or "")
        exam_spec = {"mode": exam_mode,
                     "grade": payload.grade.strip(),
                     "subject": payload.subject.strip(),
                     "chapter": payload.exam_chapter.strip(),
                     "chapter_filter": payload.exam_chapter_filter.strip(),
                     "count": max(1, min(int(payload.exam_count or 8), 40)),
                     "difficulty": payload.exam_difficulty.strip().lower(),
                     "key_text": payload.exam_key_text or "",
                     "key": key_map, "source_job_id": None}
    # same one-off keys as the upload flow (in-memory only)
    custom_provider = None
    preset_api_key = None
    if payload.ai_provider.strip() == "custom" \
            and payload.ai_custom_base_url.strip() \
            and payload.ai_custom_api_key.strip() \
            and payload.ai_custom_model.strip():
        custom_provider = {"base_url": payload.ai_custom_base_url.strip(),
                           "api_key": payload.ai_custom_api_key.strip(),
                           "model": payload.ai_custom_model.strip()}
    elif payload.ai_api_key.strip():
        preset_api_key = payload.ai_api_key.strip()
    providers = parse_providers_list(payload.ai_providers or "")
    job_id = _create_url_job(payload.url, background_tasks,
                             payload.save_to_exam, payload.grade.strip(),
                             payload.subject.strip(),
                             interactive=payload.interactive,
                             ai_provider=payload.ai_provider.strip(),
                             translate=payload.translate,
                             translate_lang=payload.translate_lang,
                             custom_provider=custom_provider,
                             preset_api_key=preset_api_key,
                             ai_providers=providers,
                             send_to_telegram=payload.send_to_telegram,
                             exam_questions_spec=exam_spec,
                             ocr_engine=payload.ocr_engine)
    return {"job_id": job_id}


@app.post("/api/validate-url")
async def validate_url_endpoint(payload: ValidateUrlRequest):
    """Validate a link WITHOUT downloading it: URL shape + DNS and
    public-IP check (the same SSRF guard the download uses).

    The Mini App Worker calls this before downloading a file itself
    (the .xlsx path — the extractor cannot fetch those): a Worker
    cannot resolve DNS, so the check lives here. Returns
    {"ok": true} or 400 with the Persian reason."""
    try:
        parsed = _validate_url(payload.url)
        await asyncio.to_thread(_resolve_public_ips, parsed.hostname)
    except UrlFetchError as exc:
        raise HTTPException(400, str(exc)) from None
    return {"ok": True}


@app.get("/api/ai-providers")
async def ai_providers():
    """AI providers configured on this server (id + label only — keys
    are never exposed). The web form fills its provider dropdown from
    here; "custom" is always offered for a one-off key."""
    providers = list_providers()
    default = default_provider()
    return {"providers": providers,
            "all_providers": list_all_providers(),
            "default": default.id if default else None,
            "configured": [p.id for p in configured_providers()]}


@app.post("/api/ai-test")
async def ai_test_endpoint(type: str = Form(""),
                           api_key: str = Form(""),
                           base_url: str = Form(""),
                           model: str = Form("")):
    """Test one AI provider with a tiny completion ("Say OK").

    Form fields: type (gemini|openai|openrouter|deepseek|custom),
    api_key, base_url, model. ALWAYS returns HTTP 200 JSON:
    {"ok": true, "provider": <type>} on success, {"ok": false,
    "error": <short Persian message>} on failure. The key is never
    echoed back, stored, or logged. The Mini App panel calls this
    before saving a provider, so a dead key or a spent quota shows up
    immediately instead of failing a whole extraction later."""
    spec = {"id": type.strip(), "type": type.strip(),
            "api_key": api_key.strip(), "base_url": base_url.strip(),
            "model": model.strip()}
    provider = provider_from_spec(spec)
    if provider is None:
        return {"ok": False,
                "error": "نوع، کلید و مدل ارائه‌دهنده را کامل وارد کنید."}
    try:
        complete(provider, "You are a test assistant.",
                 "Say OK", timeout=60.0)
    except AIProviderError as exc:
        return {"ok": False, "error": short_reason(str(exc))}
    except Exception:  # noqa: BLE001 - any other failure is a test failure
        logger.exception("ai-test failed for provider %s", provider.id)
        return {"ok": False, "error": "آزمایش ارائه‌دهنده ناموفق بود."}
    return {"ok": True, "provider": provider.id}


@app.post("/api/descriptive-to-mcq")
async def descriptive_to_mcq_endpoint(text: str = Form(""),
                                      grade: str = Form(""),
                                      subject: str = Form(""),
                                      chapter: str = Form(""),
                                      topic: str = Form(""),
                                      difficulty: str = Form(""),
                                      ai_providers: str = Form("")):
    """Design one four-choice question from a descriptive question.

    Form fields: text (the original descriptive question), grade /
    subject / chapter / topic / difficulty (grounding context),
    ai_providers (the Mini App Worker's configured failover list, as
    JSON — same shape as /api/exam-questions). ALWAYS returns HTTP
    200 JSON: {"ok": true, "question": {...}} on success, {"ok":
    false, "error": <short Persian message>} when no provider is
    configured, every provider fails, the model cannot derive a
    definite answer, or the reply is not a valid four-choice
    question. A failure never fabricates options or an answer — the
    Mini App keeps the row staged as failed so it can be retried.
    The text is never stored or logged here."""
    text = re.sub(r"\s+", " ", (text or "")).strip()
    if not text:
        return {"ok": False, "error": "متن سوال تشریحی لازم است."}
    if len(text) > 4000:
        return {"ok": False, "error": "متن سوال تشریحی بیش از حد طولانی است."}
    providers = parse_providers_list(ai_providers)
    provider_or_list = list(providers) if providers else None
    if provider_or_list is None:
        try:
            provider_or_list = resolve_provider("", None)
        except AIProviderError:
            provider_or_list = None
    context = {"field": grade.strip(), "subject": subject.strip(),
               "chapter": chapter.strip(), "topic": topic.strip(),
               "difficulty": difficulty.strip().lower()}
    try:
        question = descriptive_to_mcq(provider_or_list, text, context)
    except ExamQuestionsError as exc:
        return {"ok": False, "error": str(exc)}
    except Exception:  # noqa: BLE001 - any other failure is a conversion failure
        logger.exception("descriptive-to-mcq failed")
        return {"ok": False, "error": "تبدیل سوال ناموفق شد — دوباره تلاش کن."}
    return {"ok": True, "question": question}


@app.post("/api/explain-questions")
async def explain_questions_endpoint(questions: str = Form(""),
                                     ai_providers: str = Form("")):
    """Phase-2 wave 3 (3-4) — complete missing explanations with AI,
    only on the reviewer's explicit bulk choice in the Mini App panel.
    Form fields: questions (a JSON array of {number, question_text,
    options: {A..D} or [a, b, c, d], correct_option} — at most 50),
    ai_providers (the Mini App Worker's configured failover list, as
    JSON — same shape as /api/exam-questions). ALWAYS returns HTTP
    200 JSON: {"ok": true, "explanations": {number: text},
    "completed": N, "requested": M} on success; {"ok": false,
    "error": <short Persian message>} when no provider is configured,
    every provider fails, or the input is unusable. A failure never
    fabricates an explanation — the Mini App keeps the rows
    explanation-less so they can be retried. Nothing here is stored
    or activated: the Worker writes the returned explanations back
    with explanation_source="ai" and leaves every row PENDING_REVIEW.
    The text is never stored or logged here."""
    try:
        raw = json.loads(questions or "[]")
    except Exception:  # noqa: BLE001 - unparsable input is a client error
        return {"ok": False, "error": "فهرست سوال‌ها معتبر نیست."}
    if not isinstance(raw, list) or not raw:
        return {"ok": False, "error": "فهرست سوال‌ها خالی است."}
    if len(raw) > 50:
        return {"ok": False, "error": "حداکثر ۵۰ سوال در هر درخواست."}
    rows: list[dict] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        try:
            number = int(item.get("number"))
        except (TypeError, ValueError):
            continue
        q_text = re.sub(r"\s+", " ", str(item.get("question_text") or "")).strip()
        raw_opts = item.get("options")
        if isinstance(raw_opts, dict):
            raw_opts = [raw_opts.get(k) for k in ("A", "B", "C", "D")]
        if not isinstance(raw_opts, list) or len(raw_opts) != 4:
            continue
        opts = [re.sub(r"\s+", " ", str(o or "")).strip() for o in raw_opts]
        if len(set(opts)) != 4 or any(not o for o in opts):
            continue
        corr = (str(item.get("correct_option") or "").strip().upper()
                or None)
        if corr not in ("A", "B", "C", "D") or not q_text:
            continue
        rows.append({"number": number, "question_text": q_text,
                     "option_a": opts[0], "option_b": opts[1],
                     "option_c": opts[2], "option_d": opts[3],
                     "correct_option": corr})
    if not rows:
        return {"ok": False, "error": "هیچ سوال معتبری برای توضیح نیست."}
    providers = parse_providers_list(ai_providers)
    provider_or_list = list(providers) if providers else None
    if provider_or_list is None:
        try:
            provider_or_list = resolve_provider("", None)
        except AIProviderError:
            provider_or_list = None
    if provider_or_list is None:
        return {"ok": False,
                "error": "هیچ ارائه‌دهنده‌ای برای هوش مصنوعی پیکربندی "
                         "نشده است — در تب هوش مصنوعی پنل، ارائه‌دهنده "
                         "اضافه کن."}
    explanations: dict[int, str] = {}
    try:
        # One AI call per 8 questions (the batch size _explain_batch
        # is written for); a dead-AI failure raises the Persian
        # all-fail reason and fails the whole call — nothing partial
        # is written back by the caller. The batch call is synchronous
        # (HTTP provider call), so it runs in a worker thread: on the
        # event loop it would wedge the whole server for the call's
        # duration (observed in the 0.22.0 deploy).
        for i in range(0, len(rows), 8):
            explanations.update(await asyncio.to_thread(
                _explain_batch, provider_or_list, rows[i:i + 8]))
    except ExamQuestionsError as exc:
        return {"ok": False, "error": str(exc)}
    return {"ok": True,
            "explanations": {str(k): v for k, v in explanations.items()},
            "completed": len(explanations), "requested": len(rows)}


def _validate_mcq_rows(raw: list) -> list[dict]:
    """Validate the shared {number, question_text, options: [4]} rows
    the proofread/answer endpoints take (same shape as
    /api/explain-questions minus correct_option). Invalid items
    (missing/empty stem, not exactly 4 distinct non-empty options)
    are skipped, never errors. Options may also arrive as a dict
    {A..D}, as the explain endpoint accepts."""
    rows: list[dict] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        try:
            number = int(item.get("number"))
        except (TypeError, ValueError):
            continue
        q_text = re.sub(r"\s+", " ", str(item.get("question_text") or "")).strip()
        raw_opts = item.get("options")
        if isinstance(raw_opts, dict):
            raw_opts = [raw_opts.get(k) for k in ("A", "B", "C", "D")]
        if not isinstance(raw_opts, list) or len(raw_opts) != 4:
            continue
        opts = [re.sub(r"\s+", " ", str(o or "")).strip() for o in raw_opts]
        if len(set(opts)) != 4 or any(not o for o in opts):
            continue
        if not q_text:
            continue
        rows.append({"number": number, "question_text": q_text,
                     "option_a": opts[0], "option_b": opts[1],
                     "option_c": opts[2], "option_d": opts[3]})
    return rows


def _resolve_endpoint_providers(ai_providers: str):
    """The Mini App Worker's failover list, else the server default —
    the same resolution /api/explain-questions uses. Returns a
    Provider, a list of Providers, or None when nothing is
    configured."""
    providers = parse_providers_list(ai_providers)
    provider_or_list = list(providers) if providers else None
    if provider_or_list is None:
        try:
            provider_or_list = resolve_provider("", None)
        except AIProviderError:
            provider_or_list = None
    return provider_or_list


_NO_PROVIDER_ERROR = ("هیچ ارائه‌دهنده‌ای برای هوش مصنوعی پیکربندی "
                      "نشده است — در تب هوش مصنوعی پنل، ارائه‌دهنده "
                      "اضافه کن.")


@app.post("/api/proofread-questions")
async def proofread_questions_endpoint(questions: str = Form(""),
                                       ai_providers: str = Form("")):
    """Proofread up to 50 four-choice questions with AI (spelling /
    grammar / typos only — meaning and digits are never changed).
    Form fields: questions (a JSON array of {number, question_text,
    options: [a, b, c, d]} — at most 50), ai_providers (the Mini App
    Worker's configured failover list, as JSON — same shape as
    /api/explain-questions). One AI call per 10 questions. ALWAYS
    returns HTTP 200 JSON: {"ok": true, "suggestions": {number:
    [{field, original, suggested, reason}, ...]}, "proofread": N,
    "requested": M} on success — "proofread" counts the questions
    with at least one suggestion. {"ok": false, "error": <short
    Persian message>} when no provider is configured, every provider
    fails, or the input is unusable. A batch whose AI reply is not
    valid JSON contributes no suggestions for those questions; the
    other batches still return. Invalid rows are skipped, never
    errors. Nothing here is stored or logged."""
    try:
        raw = json.loads(questions or "[]")
    except Exception:  # noqa: BLE001 - unparsable input is a client error
        return {"ok": False, "error": "فهرست سوال‌ها معتبر نیست."}
    if not isinstance(raw, list) or not raw:
        return {"ok": False, "error": "فهرست سوال‌ها خالی است."}
    if len(raw) > 50:
        return {"ok": False, "error": "حداکثر ۵۰ سوال در هر درخواست."}
    rows = _validate_mcq_rows(raw)
    if not rows:
        return {"ok": False, "error": "هیچ سوال معتبری برای بازبینی نیست."}
    provider_or_list = _resolve_endpoint_providers(ai_providers)
    if provider_or_list is None:
        return {"ok": False, "error": _NO_PROVIDER_ERROR}
    suggestions: dict[int, list[dict]] = {}
    try:
        # The batch call is synchronous (HTTP provider call): run it
        # in a worker thread so a slow provider cannot wedge the
        # event loop and hang every other endpoint (0.22.0 incident).
        for i in range(0, len(rows), 10):
            suggestions.update(await asyncio.to_thread(
                _proofread_batch, provider_or_list, rows[i:i + 10]))
    except ExamQuestionsError as exc:
        return {"ok": False, "error": str(exc)}
    return {"ok": True,
            "suggestions": {str(k): v for k, v in suggestions.items()},
            "proofread": len(suggestions), "requested": len(rows)}


@app.post("/api/answer-questions")
async def answer_questions_endpoint(questions: str = Form(""),
                                    ai_providers: str = Form("")):
    """Answer up to 50 four-choice questions with AI. Form fields:
    questions (a JSON array of {number, question_text, options:
    [a, b, c, d]} — at most 50), ai_providers (the Mini App Worker's
    configured failover list, as JSON — same shape as
    /api/explain-questions). One AI call per 10 questions. ALWAYS
    returns HTTP 200 JSON: {"ok": true, "answers": {number:
    "A"|"B"|"C"|"D"|null}, "answered": N, "requested": M} on success
    — a null answer means the model judged the question
    undeterminable (never an invented letter); "answered" counts the
    questions the model answered with a letter. {"ok": false,
    "error": <short Persian message>} when no provider is configured,
    every provider fails, or the input is unusable. A batch whose AI
    reply is not valid JSON contributes no answers for those
    questions; the other batches still return. Invalid rows are
    skipped, never errors. Nothing here is stored or logged."""
    try:
        raw = json.loads(questions or "[]")
    except Exception:  # noqa: BLE001 - unparsable input is a client error
        return {"ok": False, "error": "فهرست سوال‌ها معتبر نیست."}
    if not isinstance(raw, list) or not raw:
        return {"ok": False, "error": "فهرست سوال‌ها خالی است."}
    if len(raw) > 50:
        return {"ok": False, "error": "حداکثر ۵۰ سوال در هر درخواست."}
    rows = _validate_mcq_rows(raw)
    if not rows:
        return {"ok": False, "error": "هیچ سوال معتبری برای پاسخ نیست."}
    provider_or_list = _resolve_endpoint_providers(ai_providers)
    if provider_or_list is None:
        return {"ok": False, "error": _NO_PROVIDER_ERROR}
    answers: dict[int, str | None] = {}
    try:
        # Synchronous provider call — worker thread, as above: never
        # block the event loop on a slow AI provider.
        for i in range(0, len(rows), 10):
            answers.update(await asyncio.to_thread(
                _answer_batch, provider_or_list, rows[i:i + 10]))
    except ExamQuestionsError as exc:
        return {"ok": False, "error": str(exc)}
    answered = sum(1 for v in answers.values() if v is not None)
    return {"ok": True,
            "answers": {str(k): v for k, v in answers.items()},
            "answered": answered, "requested": len(rows)}


@app.get("/api/telegram-status")
async def telegram_status():
    """Whether web extractions can be delivered to Telegram: true
    only when the bot token + chat id are set on this server
    (TELEGRAM_BOT_TOKEN + TELEGRAM_CHAT_ID). The token here is
    send-only — this service never polls Telegram, so it cannot
    create a second (phantom) bot instance."""
    return {"configured": telegram_configured()}


class AiKeyRequest(BaseModel):
    provider: str = ""
    api_key: str = ""


@app.post("/api/ai-keys")
async def save_ai_key(payload: AiKeyRequest):
    """Save one preset provider's key on the server (web panel: enter
    once). The key is stored in a 0600 file on the server, never
    returned by any endpoint, and never written to job data. Only
    presets are savable — a custom provider needs its base URL and
    model on every extraction."""
    provider = payload.provider.strip()
    api_key = payload.api_key.strip()
    if len(api_key) > 500:
        raise HTTPException(400, "کلید بیش از حد طولانی است.")
    try:
        save_key(provider, api_key)
    except ValueError:
        raise HTTPException(
            400, "فقط کلید جمینای، OpenAI، OpenRouter یا DeepSeek قابل "
                 "ذخیره است.") from None
    return {"provider": provider, "saved": True}


@app.delete("/api/ai-keys/{provider}")
async def delete_ai_key(provider: str):
    """Delete a panel-saved key. An env key (Railway) is untouched:
    deleting the saved key only falls back to it (or to no key)."""
    deleted = delete_saved_key(provider.strip())
    return {"provider": provider.strip(), "deleted": deleted}


@app.get("/api/jobs/{job_id}")
async def job_status(job_id: str):
    job = _get_job(job_id)
    if not job:
        raise HTTPException(404, "کاری با این شناسه یافت نشد.")
    return {"job_id": job_id, "filename": job["filename"],
            "status": job["status"], "progress": job["progress"],
            "created_at": job.get("created_at"),
            "error": job.get("error"),
            "save_to_exam": job.get("save_to_exam", False),
            "exam": job.get("exam"),
            "exam_questions": job.get("exam_questions"),
            "inbook_questions": job.get("inbook_questions"),
            "interactive": job.get("interactive", True),
            "ocr_engine": job.get("ocr_engine", "tesseract"),
            "ai": job.get("ai"),
            "translation": job.get("translation")}


def _ai_step_reason(job_id: str, step: str) -> str | None:
    """The recorded reason an AI step produced nothing ("skipped: ...",
    "failed: ...", "empty: ..."), or None when the step succeeded or
    never ran. The reason lives in result["ai_status"] (extracted.json)
    so it survives a restart — a missing key or a failed call must
    fail VISIBLY, never silently produce nothing."""
    try:
        extracted = json.loads(
            (_job_dir(job_id) / "extracted.json").read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return None
    reason = (extracted.get("ai_status") or {}).get(step)
    if reason and reason != "ok":
        return reason
    return None


@app.get("/api/jobs/{job_id}/concepts")
async def job_concepts(job_id: str):
    """The Mini App keyword payload for a converted book: concepts.json
    (term, page, explanation, example, related, chapter) produced by
    the interactive layer — one AI call per chapter, grounded in the
    chapter text, the term verbatim in the text. 404 when the job
    never ran with interactive=true or produced no concepts; 409
    while the job is still running; 503 with the recorded reason when
    the AI step visibly failed (no provider configured, call failed,
    or the model produced nothing valid)."""
    p = _job_dir(job_id) / "concepts.json"
    if not p.exists():
        job = _get_job(job_id)
        if not job:
            raise HTTPException(404, "کاری با این شناسه یافت نشد.")
        if job["status"] in ("queued", "processing"):
            raise HTTPException(409, "concepts are not ready yet")
        reason = _ai_step_reason(job_id, "concepts")
        if reason:
            raise HTTPException(503, reason)
        raise HTTPException(
            404, "این کار مفهومی نساخت (شاید بدون لایهٔ تعاملی تبدیل شده است).")
    return JSONResponse(json.loads(p.read_text(encoding="utf-8")))


@app.get("/api/jobs/{job_id}/keypoints")
async def job_keypoints(job_id: str):
    """The Mini App key-points payload for a converted book:
    keypoints.json ({chapters: [{chapter, start_page, end_page,
    points: [], important_sentences: [{sentence, page}]}]}) produced
    by the interactive layer — one AI call per chapter, grounded in
    the chapter text (points share their words with the chapter;
    sentences are quoted verbatim). 404 when the job never ran with
    interactive=true or produced no key points; 409 while the job is
    still running; 503 with the recorded reason when the AI step
    visibly failed (no provider configured, call failed, or the model
    produced nothing valid)."""
    p = _job_dir(job_id) / "keypoints.json"
    if not p.exists():
        job = _get_job(job_id)
        if not job:
            raise HTTPException(404, "کاری با این شناسه یافت نشد.")
        if job["status"] in ("queued", "processing"):
            raise HTTPException(409, "key points are not ready yet")
        reason = _ai_step_reason(job_id, "key_points")
        if reason:
            raise HTTPException(503, reason)
        raise HTTPException(
            404, "این کار نکتهٔ کلیدی نساخت (شاید بدون لایهٔ تعاملی تبدیل شده است).")
    return JSONResponse(json.loads(p.read_text(encoding="utf-8")))


@app.get("/api/jobs/{job_id}/inbook-questions")
async def job_inbook_questions(job_id: str):
    """The Mini App in-book payload for an in-book job (see POST
    /api/inbook-questions): questions printed inside the book, with
    answer_source + options_source, plus rejected rows and counts.
    404 while the job is still running or when the job found no
    questions path (a book with no questions still returns a payload
    with 0 questions once done)."""
    p = _job_dir(job_id) / "inbook-questions.json"
    if not p.exists():
        job = _get_job(job_id)
        if not job:
            raise HTTPException(404, "کاری با این شناسه یافت نشد.")
        if job["status"] in ("queued", "processing"):
            raise HTTPException(409, "questions are not ready yet")
        summary = (job.get("inbook_questions") or {}).get("error") or ""
        raise HTTPException(404, "این کار سؤالی پیدا نکرد. " + summary)
    return JSONResponse(json.loads(p.read_text(encoding="utf-8")))


@app.get("/api/jobs/{job_id}/exam-questions")
async def job_exam_questions(job_id: str):
    """The Mini App question payload for an exam-questions job (see
    POST /api/exam-questions): questions with correct answer +
    explanation, plus rejected rows and counts. 404 while the job is
    still running or when the job never made questions."""
    p = _job_dir(job_id) / "exam-questions.json"
    if not p.exists():
        job = _get_job(job_id)
        if not job:
            raise HTTPException(404, "کاری با این شناسه یافت نشد.")
        if job["status"] in ("queued", "processing"):
            raise HTTPException(409, "questions are not ready yet")
        summary = (job.get("exam_questions") or {}).get("error") or ""
        raise HTTPException(404, "این کار سؤالی نساخت. " + summary)
    return JSONResponse(json.loads(p.read_text(encoding="utf-8")))


@app.get("/api/jobs/{job_id}/result")
async def job_result(job_id: str):
    job = _get_job(job_id)
    if not job:
        raise HTTPException(404, "کاری با این شناسه یافت نشد.")
    if job["status"] != "done":
        raise HTTPException(409, f"Job is {job['status']}")
    p = _job_dir(job_id) / "extracted.json"
    if not p.exists():
        raise HTTPException(404, "نتیجهٔ این کار روی دیسک یافت نشد.")
    return JSONResponse(json.loads(p.read_text(encoding="utf-8")))


@app.get("/api/jobs/{job_id}/book.html")
async def job_book(job_id: str):
    p = _job_dir(job_id) / "book.html"
    if not p.exists():
        raise HTTPException(404, "صفحهٔ کتاب یافت نشد (کار هنوز تمام نشده است؟)")
    return FileResponse(p, media_type="text/html")


@app.get("/api/jobs/{job_id}/images/{name}")
async def job_image(job_id: str, name: str):
    p = _job_dir(job_id) / "images" / name
    if not p.exists():
        raise HTTPException(404, "تصویر یافت نشد.")
    return FileResponse(p)


@app.get("/api/jobs/{job_id}/download")
async def job_download(job_id: str):
    job = _get_job(job_id)
    if not job:
        raise HTTPException(404, "کاری با این شناسه یافت نشد.")
    if job["status"] != "done":
        raise HTTPException(409, f"Job is {job['status']}")
    d = _job_dir(job_id)
    zpath = d / "output.zip"
    if not zpath.exists():
        # a job restored from an older run without a cached ZIP
        zpath = await asyncio.to_thread(_build_zip, job_id)
    stem = Path(job["filename"]).stem
    return FileResponse(zpath, media_type="application/zip",
                        filename=f"{stem}-extracted.zip")


@app.get("/api/jobs/{job_id}/document.docx")
async def job_document_docx(job_id: str):
    job = _get_job(job_id)
    if not job:
        raise HTTPException(404, "کاری با این شناسه یافت نشد.")
    if job["status"] != "done":
        raise HTTPException(409, f"Job is {job['status']}")
    p = _job_dir(job_id) / "document.docx"
    if not p.exists():
        raise HTTPException(404, "فایل ورد یافت نشد.")
    return FileResponse(
        p, media_type="application/vnd.openxmlformats-officedocument."
                      "wordprocessingml.document",
        filename=f"{Path(job['filename']).stem}.docx")


@app.get("/api/jobs/{job_id}/exam-bundle")
async def job_exam_bundle(job_id: str):
    """The per-chapter exam bundle (ZIP) — only when the job was started
    with save_to_exam and the book could be split into chapters."""
    job = _get_job(job_id)
    if not job:
        raise HTTPException(404, "کاری با این شناسه یافت نشد.")
    if job["status"] != "done":
        raise HTTPException(409, f"Job is {job['status']}")
    p = _job_dir(job_id) / "exam-bundle.zip"
    if not p.exists():
        raise HTTPException(404, "بستهٔ آزمون برای این کار ساخته نشده است.")
    stem = Path(job["filename"]).stem
    return FileResponse(p, media_type="application/zip",
                        filename=f"{stem}-exam-bundle.zip")


@app.get("/api/jobs/{job_id}/exam-manifest")
async def job_exam_manifest(job_id: str):
    p = _job_dir(job_id) / "exam-manifest.json"
    if not p.exists():
        raise HTTPException(404, "بستهٔ آزمون برای این کار ساخته نشده است.")
    return JSONResponse(json.loads(p.read_text(encoding="utf-8")))


@app.get("/api/jobs/{job_id}/exam-manifest-full")
async def job_exam_manifest_full(job_id: str):
    """The full per-chapter exam manifest (images-manifest.json): chapters
    with their text, and every image with its chapter, page and caption.
    Only when the job was started with save_to_exam and the book could be
    split into chapters. Used by the Apps Script exam maker to pull the
    book's text and real images into Google Drive without the ZIP."""
    p = _job_dir(job_id) / "exam" / "images-manifest.json"
    if not p.exists():
        raise HTTPException(404, "فهرست کامل تصاویر برای این کار ساخته نشده است.")
    return JSONResponse(json.loads(p.read_text(encoding="utf-8")))


@app.get("/api/jobs/{job_id}/full.txt")
async def job_full_text(job_id: str):
    job = _get_job(job_id)
    if not job:
        raise HTTPException(404, "کاری با این شناسه یافت نشد.")
    if job["status"] != "done":
        raise HTTPException(409, f"Job is {job['status']}")
    p = _job_dir(job_id) / "full.txt"
    if not p.exists():
        raise HTTPException(404, "متن کامل یافت نشد.")
    return FileResponse(p, media_type="text/plain; charset=utf-8",
                        filename=f"{Path(job['filename']).stem}.txt")


@app.get("/api/jobs/{job_id}/translated.txt")
async def job_translated_text(job_id: str):
    """The translated full text — only when the job was started with
    translate on and the provider produced a translation."""
    job = _get_job(job_id)
    if not job:
        raise HTTPException(404, "کاری با این شناسه یافت نشد.")
    if job["status"] != "done":
        raise HTTPException(409, f"Job is {job['status']}")
    p = _job_dir(job_id) / "translated.txt"
    if not p.exists():
        raise HTTPException(404, "ترجمه‌ای برای این کار ساخته نشده است.")
    return FileResponse(p, media_type="text/plain; charset=utf-8",
                        filename=f"{Path(job['filename']).stem}-translated.txt")


app.mount("/", StaticFiles(directory=str(BASE_DIR / "static"), html=True), name="static")

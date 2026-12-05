"""Doc Extractor — Persian-first document extraction web app.

FastAPI + Uvicorn. Upload PDF / DOCX / EPUB / HTML / TXT / MD, get the full
text (exact, all languages), all images, tables and charts as faithful
structured data (JSON + ZIP with full.txt, document.md, tables/*.csv,
images/*). Scanned PDF pages are OCR'd (Tesseract, fas+eng).

Limits: 100 MB upload, 500 pages/file. Jobs live in memory + temp dir and
are auto-deleted after 2 hours. No DB, no auth (public demo).
"""

from __future__ import annotations

import asyncio
import csv
import io
import json
import shutil
import threading
import time
import uuid
import zipfile
from pathlib import Path

from fastapi import BackgroundTasks, FastAPI, File, HTTPException, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from app.extract import SUPPORTED, extract_file
from app.render_book import write_book_html

BASE_DIR = Path(__file__).resolve().parent.parent
JOBS_DIR = BASE_DIR / "jobs"
JOBS_DIR.mkdir(exist_ok=True)

MAX_BYTES = 100 * 1024 * 1024
JOB_TTL_SECONDS = 2 * 60 * 60

from contextlib import asynccontextmanager


@asynccontextmanager
async def lifespan(app: FastAPI):
    async def cleaner():
        while True:
            await asyncio.sleep(600)
            now = time.time()
            with jobs_lock:
                stale = [jid for jid, j in jobs.items()
                         if now - j["created_at"] > JOB_TTL_SECONDS]
                for jid in stale:
                    jobs.pop(jid, None)
                    shutil.rmtree(_job_dir(jid), ignore_errors=True)
    task = asyncio.create_task(cleaner())
    yield
    task.cancel()


app = FastAPI(title="Doc Extractor", version="1.0.0", lifespan=lifespan)

jobs: dict[str, dict] = {}
jobs_lock = threading.Lock()


def _job_dir(job_id: str) -> Path:
    return JOBS_DIR / job_id


def _set(job_id: str, **kw):
    with jobs_lock:
        if job_id in jobs:
            jobs[job_id].update(kw)


def _progress(job_id: str):
    def cb(done: int, total: int):
        _set(job_id, progress=round(done / max(1, total), 4))
    return cb


def _write_outputs(job_id: str, result: dict) -> None:
    """Write extracted.json, full.txt, document.md, book.html, tables/*.csv."""
    d = _job_dir(job_id)
    (d / "extracted.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    write_book_html(result, d)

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


def _run_extraction(job_id: str, filename: str, input_path: Path):
    try:
        _set(job_id, status="processing", progress=0.0)
        out_dir = _job_dir(job_id)
        result = extract_file(input_path, out_dir, _progress(job_id))
        _write_outputs(job_id, result)
        _set(job_id, status="done", progress=1.0, result=result)
    except Exception as exc:  # noqa: BLE001
        _set(job_id, status="error", error=str(exc))




@app.post("/api/extract")
async def extract_endpoint(background_tasks: BackgroundTasks,
                           file: UploadFile = File(...)):
    ext = Path(file.filename or "").suffix.lower()
    if ext not in SUPPORTED:
        raise HTTPException(400, f"Unsupported file type: {ext or '(none)'} — "
                                 f"supported: {', '.join(SUPPORTED)}")
    data = await file.read()
    if len(data) > MAX_BYTES:
        raise HTTPException(413, "File is larger than 100 MB")
    job_id = uuid.uuid4().hex[:12]
    d = _job_dir(job_id)
    d.mkdir(parents=True, exist_ok=True)
    input_path = d / ("input" + ext)
    input_path.write_bytes(data)
    with jobs_lock:
        jobs[job_id] = {"job_id": job_id, "filename": file.filename,
                        "status": "queued", "progress": 0.0,
                        "created_at": time.time()}
    background_tasks.add_task(_run_extraction, job_id, file.filename, input_path)
    return {"job_id": job_id}


@app.get("/api/jobs/{job_id}")
async def job_status(job_id: str):
    with jobs_lock:
        job = jobs.get(job_id)
    if not job:
        raise HTTPException(404, "Job not found")
    return {"job_id": job_id, "filename": job["filename"],
            "status": job["status"], "progress": job["progress"],
            "error": job.get("error")}


@app.get("/api/jobs/{job_id}/result")
async def job_result(job_id: str):
    with jobs_lock:
        job = jobs.get(job_id)
    if not job:
        raise HTTPException(404, "Job not found")
    if job["status"] != "done":
        raise HTTPException(409, f"Job is {job['status']}")
    return JSONResponse(job["result"])


@app.get("/api/jobs/{job_id}/book.html")
async def job_book(job_id: str):
    p = _job_dir(job_id) / "book.html"
    if not p.exists():
        raise HTTPException(404, "Book page not found (job not done?)")
    return FileResponse(p, media_type="text/html")


@app.get("/api/jobs/{job_id}/images/{name}")
async def job_image(job_id: str, name: str):
    p = _job_dir(job_id) / "images" / name
    if not p.exists():
        raise HTTPException(404, "Image not found")
    return FileResponse(p)


@app.get("/api/jobs/{job_id}/download")
async def job_download(job_id: str):
    with jobs_lock:
        job = jobs.get(job_id)
    if not job:
        raise HTTPException(404, "Job not found")
    if job["status"] != "done":
        raise HTTPException(409, f"Job is {job['status']}")
    d = _job_dir(job_id)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name in ("extracted.json", "full.txt", "document.md", "book.html"):
            zf.write(d / name, name)
        for f in sorted((d / "tables").glob("*.csv")):
            zf.write(f, "tables/" + f.name)
        for f in sorted((d / "images").glob("*")):
            zf.write(f, "images/" + f.name)
    buf.seek(0)
    stem = Path(job["filename"]).stem
    return _zip_response(buf, stem)


def _zip_response(buf: io.BytesIO, stem: str):
    from fastapi.responses import StreamingResponse
    buf.seek(0)
    return StreamingResponse(
        buf, media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{stem}-extracted.zip"'})


app.mount("/", StaticFiles(directory=str(BASE_DIR / "static"), html=True), name="static")

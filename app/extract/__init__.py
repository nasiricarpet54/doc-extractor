"""Dispatcher: pick the extractor by file extension."""

from __future__ import annotations

from pathlib import Path

from .docx import extract_docx
from .documents import extract_epub, extract_html, extract_text
from .pdf import extract_pdf
from .xlsx import extract_xlsx

EXTRACTORS = {
    ".pdf": ("pdf", extract_pdf),
    ".docx": ("docx", extract_docx),
    ".epub": ("epub", extract_epub),
    ".html": ("html", extract_html),
    ".htm": ("html", extract_html),
    ".txt": ("txt", extract_text),
    ".md": ("md", extract_text),
    # Excel as a book (Phase 2.3): sheets become sections, tabular rows
    # become table blocks. The old binary .xls is NOT supported —
    # openpyxl cannot read it; re-save the file as .xlsx.
    ".xlsx": ("xlsx", extract_xlsx),
}

SUPPORTED = sorted(EXTRACTORS)


def extract_file(path: Path, out_dir: Path, progress_cb=None,
                 ocr_engine: str = "tesseract") -> dict:
    ext = path.suffix.lower()
    if ext not in EXTRACTORS:
        raise ValueError(f"Unsupported file type: {ext or '(none)'} — "
                         f"supported: {', '.join(SUPPORTED)}")
    _, fn = EXTRACTORS[ext]
    if ext == ".pdf":
        # only the PDF extractor OCRs scanned pages
        result = fn(path, out_dir, progress_cb, ocr_engine=ocr_engine)
    else:
        result = fn(path, out_dir, progress_cb)
    # strict pagination: every block carries its page number explicitly
    for page in result["pages"]:
        for b in page["blocks"]:
            b["page"] = page["page"]
    return result

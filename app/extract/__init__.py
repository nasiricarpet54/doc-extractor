"""Dispatcher: pick the extractor by file extension."""

from __future__ import annotations

from pathlib import Path

from .docx import extract_docx
from .documents import extract_epub, extract_html, extract_text
from .pdf import extract_pdf

EXTRACTORS = {
    ".pdf": ("pdf", extract_pdf),
    ".docx": ("docx", extract_docx),
    ".epub": ("epub", extract_epub),
    ".html": ("html", extract_html),
    ".htm": ("html", extract_html),
    ".txt": ("txt", extract_text),
    ".md": ("md", extract_text),
}

SUPPORTED = sorted(EXTRACTORS)


def extract_file(path: Path, out_dir: Path, progress_cb=None) -> dict:
    ext = path.suffix.lower()
    if ext not in EXTRACTORS:
        raise ValueError(f"Unsupported file type: {ext or '(none)'} — "
                         f"supported: {', '.join(SUPPORTED)}")
    _, fn = EXTRACTORS[ext]
    result = fn(path, out_dir, progress_cb)
    # strict pagination: every block carries its page number explicitly
    for page in result["pages"]:
        for b in page["blocks"]:
            b["page"] = page["page"]
    return result

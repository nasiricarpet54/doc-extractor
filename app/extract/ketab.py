"""Ketab OCR as an optional OCR engine for scanned Persian pages.

Ketab OCR (https://github.com/iw4p/ketab-ocr, Apache-2.0) reads printed
Persian with a 5.6M-parameter ONNX reader on CPU — no PyTorch, no GPU.
Measured on this project's own fixtures (2026-12-10, see
~/workspace/ketab-ocr-test/REPORT.md):

- fixture pages (exact ground truth): Ketab book pipeline CER 0.00% vs
  Tesseract fas+eng 6.37% / 1.79% — ZWNJ intact, watermark ignored;
- real textbook page (C405 math, p.10): book pipeline 12.4 s, prose
  nearly perfect, diagrams kept as pictures; Tesseract 76 s with garbage
  tokens and jumbled order.

Two entry points exist in the package and they behave very differently:
``KetabOCR.read`` (the line API) is for line images — on a full complex
page it took 307 s and returned NOTHING. The book pipeline
(``analyze_page`` per rendered page) is the one used here: fast
(~12-22 s/page on this VM) and accurate, with reading order, roles and
boxes per line.

Rules of this module (hybrid design):
- opt-in only: the caller asks for engine "ketab" (or "dual", or
  "triple" — see app/extract/dual_ocr.py and microscopy.py);
  anything else (or a missing package) means Tesseract. The
  live default stays Tesseract until a real-book pilot proves the switch.
- "dual" runs BOTH engines on an OCR-needed page (see
  app/extract/dual_ocr.py): agreement is accepted, disagreement is
  flagged with both readings kept, and the accepted text for a
  disagreed line is the Ketab reading. A missing/failed engine
  degrades to the other one, honestly recorded.
- a Ketab failure (import, model download, empty result) never raises
  here: the caller falls back to Tesseract. An empty page is a failure,
  not a result — a silently empty page must never ship.
- lines whose role is out of the running text (running header, page
  number, figure text, ornament, table text) are dropped, mirroring the
  book pipeline's own OUT_OF_FLOW rule.
- digit-artifact lines are dropped: the book pipeline once read a light
  CamScanner watermark zone as ``5555555555`` (one digit repeated).
  ``is_garbage_ocr_line`` in the caller would drop it too (pure digits,
  no operator), but the filter lives here as well so the failure mode is
  documented where the engine is used.
"""

from __future__ import annotations

import logging
import re
from pathlib import Path

logger = logging.getLogger(__name__)

ENGINE_TESSERACT = "tesseract"
ENGINE_KETAB = "ketab"
ENGINE_DUAL = "dual"
ENGINE_MICROSCOPY = "microscopy"
ENGINE_TRIPLE = "triple"

# A line that is one digit repeated 5+ times and nothing else, e.g. the
# watermark zone of a scanned page read as "5555555555". Real content is
# never that: a page number is 1-3 digits, a real number varies.
_DIGIT_ARTIFACT = re.compile(r"^([0-9۰-۹])\1{4,}$")

_MODELS = None


def normalize_engine(value: str | None) -> str:
    """Engine names: "ketab" stays "ketab", "dual" stays "dual",
    "triple" stays "triple", "microscopy" stays "microscopy";
    anything else (including None) is Tesseract (the default)."""
    v = (value or "").strip().lower()
    if v == ENGINE_KETAB:
        return ENGINE_KETAB
    if v == ENGINE_DUAL:
        return ENGINE_DUAL
    if v == ENGINE_TRIPLE:
        return ENGINE_TRIPLE
    if v == ENGINE_MICROSCOPY:
        return ENGINE_MICROSCOPY
    return ENGINE_TESSERACT


def is_ketab_available() -> bool:
    """True when the ketab_ocr package imports (it is an optional dep)."""
    try:
        import importlib.util

        return importlib.util.find_spec("ketab_ocr") is not None
    except Exception:  # noqa: BLE001
        return False


def is_digit_artifact(text: str) -> bool:
    """True for a line that is a single digit repeated 5+ times."""
    return bool(_DIGIT_ARTIFACT.match((text or "").strip()))


def _get_models():
    """Load (once per process) and cache the Ketab book-pipeline models.

    The first call downloads the ONNX models from the Hugging Face Hub
    into the standard cache and takes ~1 minute on this VM; later calls
    in the same process take seconds.
    """
    global _MODELS
    if _MODELS is None:
        from ketab_ocr.book.convert import load_models

        _MODELS = load_models()
    return _MODELS


def run_ketab_page(image, name: str = "page") -> list[dict]:
    """Read one rendered page image with the Ketab book pipeline.

    ``image`` is a PIL image (the 300-DPI render, same pixels Tesseract
    reads). Returns raw OCR lines in the shape ``_run_tesseract_tsv``
    returns — ``{"text", "bbox_px", "conf"}`` with boxes in render
    pixels — in reading order, so the caller can run the exact same
    grouping, garbage filtering and scoring as for Tesseract.

    Raises on any failure (import, model load, analysis): the caller
    treats that as "fall back to Tesseract", never as an empty page.
    Returns [] only when the page genuinely has no readable lines.
    """
    from ketab_ocr.book.analyze import analyze_page
    from ketab_ocr.book.roles import OUT_OF_FLOW

    models = _get_models()
    result = analyze_page(models, name, image)
    raw: list[dict] = []
    for line in result.page.in_order():
        if line.role in OUT_OF_FLOW:
            continue
        text = (line.text or "").strip()
        if not text or is_digit_artifact(text):
            continue
        x0, y0, x1, y1 = (int(v) for v in line.box)
        raw.append({"text": text, "bbox_px": [x0, y0, x1, y1], "conf": 100.0})
    return raw


def run_ketab_page_safe(image, name: str = "page") -> list[dict]:
    """Like ``run_ketab_page`` but never raises: [] on any failure."""
    try:
        if not is_ketab_available():
            return []
        return run_ketab_page(image, name)
    except Exception:  # noqa: BLE001
        logger.warning("ketab OCR failed for %s; falling back to tesseract",
                       name, exc_info=True)
        return []

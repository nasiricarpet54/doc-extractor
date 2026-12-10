"""Ketab OCR engine tests (opt-in; the default stays Tesseract).

The Ketab book pipeline reads scanned Persian pages more accurately
than Tesseract on this project's fixtures (measured 2026-12-10, see
~/workspace/ketab-ocr-test/REPORT.md): CER 0.00% on both fixture pages
vs 6.37% / 1.79% for the extractor's Tesseract recipe. These tests run
the extractor's own pipeline with ocr_engine="ketab" and assert the
same guarantees the Tesseract tests assert — merged paragraphs in
reading order, no watermark garbage, no silently empty page — plus the
Ketab-specific ones: the watermark digit artifact is filtered, the
per-page record names the engine, and a Ketab failure falls back to
Tesseract instead of shipping an empty page.

Skipped when ketab_ocr is not installed (optional dependency). The
first run downloads the ONNX models from the Hugging Face Hub, so
these tests take ~1-2 minutes the first time, seconds after that.
"""

from __future__ import annotations

import pytest

from app.extract import extract_file
from app.extract.ketab import is_digit_artifact, normalize_engine
from tests.make_samples import FA_SCAN_LINES, SAMPLES, SCAN_PARA_LINES

ketab_ocr = pytest.importorskip("ketab_ocr")


def all_text(result: dict) -> str:
    parts = []
    for page in result["pages"]:
        for b in page["blocks"]:
            if "text" in b:
                parts.append(b["text"])
    return "\n".join(parts)


def test_ketab_para_exact(tmp_path):
    """Ketab reads the fixture page exactly — ZWNJ intact, in order.

    Unlike the Tesseract test (which asserts key phrases because
    Tesseract misreads words here), Ketab is exact on this render, so
    assert the full sentences.
    """
    result = extract_file(SAMPLES / "sample_scanned_para.pdf", tmp_path,
                          ocr_engine="ketab")
    text = " ".join(all_text(result).split())
    for line in SCAN_PARA_LINES:
        assert " ".join(line.split()) in text, f"line missing: {line!r}"
    assert text.index("آزمون ریاضی") < text.index("شصت دقیقه")
    page1_blocks = [b for b in result["pages"][0]["blocks"]
                    if b.get("type") == "text" and not b.get("notice")]
    assert len(page1_blocks) <= 4, f"fragments not merged: {len(page1_blocks)}"
    # the per-page record names the engine that actually read the page
    assert result["pages"][0].get("ocr", {}).get("engine") == "ketab"


def test_ketab_no_digit_artifact(tmp_path):
    """The watermark zone read as a digit run must not survive.

    The book pipeline once read the light CamScanner watermark /
    "@ @ @ cpl" zone as "5555555555" (one digit repeated). The extractor
    must not show it — neither the artifact nor the watermark text.
    """
    result = extract_file(SAMPLES / "sample_scanned_para.pdf", tmp_path,
                          ocr_engine="ketab")
    text = all_text(result)
    assert "۵۵۵۵۵۵۵۵۵۵" not in text
    assert "5555555555" not in text
    for bad in ("camscanner", "CamScanner", "@ @ @", "cpl"):
        assert bad not in text, f"watermark/garbage survived: {bad!r}"


def test_ketab_scan_page(tmp_path):
    """The four short lines come back exactly, in order."""
    result = extract_file(SAMPLES / "sample_scanned.pdf", tmp_path,
                          ocr_engine="ketab")
    text = " ".join(all_text(result).split())
    for line in FA_SCAN_LINES:
        assert line in text, f"line missing: {line!r}"
    assert text.index("مطالعات اجتماعی") < text.index("کتاب چهارم دبستان")


def test_ketab_blank_page_notice(tmp_path):
    """The blank page still shows a Persian notice (never silently empty)."""
    result = extract_file(SAMPLES / "sample_scanned_para.pdf", tmp_path,
                          ocr_engine="ketab")
    assert len(result["pages"]) == 2
    page2 = result["pages"][1]
    notice = [b for b in page2["blocks"] if b.get("notice")]
    assert notice, "blank page has no failure notice"
    assert "متن این صفحه استخراج نشد" in notice[0]["text"]
    ocr = page2.get("ocr") or {}
    assert ocr.get("status") in ("empty", "skipped")
    assert ocr.get("words", 0) == 0


def test_ketab_failure_falls_back_to_tesseract(tmp_path, monkeypatch):
    """A Ketab failure must fall back to Tesseract, not ship an empty page.

    Simulate a model-load failure; the extraction still succeeds via
    Tesseract and the per-page record honestly says so.
    """
    def _boom():
        raise RuntimeError("model load failed")

    monkeypatch.setattr("app.extract.ketab._get_models", _boom)
    result = extract_file(SAMPLES / "sample_scanned_para.pdf", tmp_path,
                          ocr_engine="ketab")
    text = " ".join(all_text(result).split())
    for phrase in ("این یک آزمون ریاضی است", "زمان آزمون شصت دقیقه است"):
        assert phrase in text, f"fallback lost phrase: {phrase!r}"
    assert result["pages"][0].get("ocr", {}).get("engine") == "tesseract"


def test_is_digit_artifact():
    assert is_digit_artifact("۵۵۵۵۵۵۵۵۵۵")
    assert is_digit_artifact("55555")
    assert not is_digit_artifact("۵۵۵")  # short runs are real (page numbers)
    assert not is_digit_artifact("۱۲۳۴۵")  # varied digits are real numbers
    assert not is_digit_artifact("۱۰۰۰۰")
    assert not is_digit_artifact("")
    assert not is_digit_artifact("hello")


def test_normalize_engine():
    assert normalize_engine("ketab") == "ketab"
    assert normalize_engine("KETAB") == "ketab"
    assert normalize_engine(" ketab ") == "ketab"
    assert normalize_engine("tesseract") == "tesseract"
    assert normalize_engine("bogus") == "tesseract"
    assert normalize_engine("") == "tesseract"
    assert normalize_engine(None) == "tesseract"

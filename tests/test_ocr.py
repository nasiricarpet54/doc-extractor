"""OCR tests for scanned pages: fragments merge into paragraphs in the
right reading order, watermark/garbage lines are dropped, no visible OCR
badge in book.html, and a page that yields no text shows a Persian notice
and records its per-page OCR status."""

from __future__ import annotations

from app.extract import extract_file
from app.render_book import render_book_html
from tests.make_samples import SAMPLES, SCAN_PARA_LINES


def all_text(result: dict) -> str:
    parts = []
    for page in result["pages"]:
        for b in page["blocks"]:
            if "text" in b:
                parts.append(b["text"])
    return "\n".join(parts)


def test_scanned_para_merged(tmp_path):
    """The scanned sentences come back as merged paragraphs, in order.

    Tesseract misreads individual words on a synthetic render (e.g.
    «نمره» -> «مره»), so assert on key phrases and order, not on exact
    lines — the point is paragraphs, not per-word OCR perfection.
    """
    result = extract_file(SAMPLES / "sample_scanned_para.pdf", tmp_path)
    text = " ".join(all_text(result).split())
    for phrase in ("این یک آزمون ریاضی است", "مسئله‌ها را با دقت حل کند",
                   "زمان آزمون شصت دقیقه است"):
        assert phrase in text, f"OCR phrase missing: {phrase!r} (got {text!r})"
    # reading order: the first sentence precedes the last one
    assert text.index("آزمون ریاضی") < text.index("شصت دقیقه")
    # paragraphs merged: the scanned page has few blocks, not one per word
    page1_blocks = [b for b in result["pages"][0]["blocks"]
                    if b.get("type") == "text" and not b.get("notice")]
    assert len(page1_blocks) <= 4, f"fragments not merged: {len(page1_blocks)}"


def test_scanned_para_no_watermark_garbage(tmp_path):
    result = extract_file(SAMPLES / "sample_scanned_para.pdf", tmp_path)
    text = all_text(result)
    for bad in ("camscanner", "CamScanner", "@ @ @", "cpl"):
        assert bad not in text, f"watermark/garbage survived: {bad!r}"


def test_scanned_para_no_ocr_badge(tmp_path):
    """No visible OCR badge in the rendered page (provenance is JSON-only)."""
    result = extract_file(SAMPLES / "sample_scanned_para.pdf", tmp_path)
    html_doc = render_book_html(result)
    assert "ocr-badge" not in html_doc
    assert ">OCR<" not in html_doc


def test_blank_page_notice_and_status(tmp_path):
    """The blank page shows a Persian notice and records OCR status."""
    result = extract_file(SAMPLES / "sample_scanned_para.pdf", tmp_path)
    assert len(result["pages"]) == 2
    page2 = result["pages"][1]
    notice = [b for b in page2["blocks"] if b.get("notice")]
    assert notice, "blank page has no failure notice"
    assert "متن این صفحه استخراج نشد" in notice[0]["text"]
    ocr = page2.get("ocr") or {}
    assert ocr.get("status") in ("empty", "skipped")
    assert ocr.get("words", 0) == 0
    # the notice is rendered in book.html
    html_doc = render_book_html(result)
    assert "متن این صفحه استخراج نشد" in html_doc


def test_every_page_has_text_or_notice(tmp_path):
    """No page is silently image-only: text or a visible notice."""
    result = extract_file(SAMPLES / "sample_scanned_para.pdf", tmp_path)
    for page in result["pages"]:
        texts = [b for b in page["blocks"] if b.get("type") == "text"]
        assert texts, f"page {page['page']} has no text block at all"

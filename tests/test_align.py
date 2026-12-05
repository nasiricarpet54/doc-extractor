"""Language-dependent alignment tests: Persian/Arabic blocks are justified
or right (never left); Latin blocks are justified or left (never right).
Checked in both book.html and the generated .docx."""

from __future__ import annotations

import re

from docx import Document

from app.extract import extract_file
from app.render_book import render_book_html
from app.render_docx import write_document_docx
from tests.make_samples import SAMPLES

FA_LETTER = re.compile(r"[\u0600-\u06FF]")
LAT_LETTER = re.compile(r"[A-Za-z]")


def block_texts(result: dict):
    """Yield (text, align) for every text block."""
    for page in result["pages"]:
        for b in page["blocks"]:
            if "text" in b:
                yield b["text"], b.get("style", {}).get("align", "left")


def test_align_json(tmp_path):
    result = extract_file(SAMPLES / "sample_align.pdf", tmp_path)
    for text, align in block_texts(result):
        n_fa = len(FA_LETTER.findall(text))
        n_lat = len(LAT_LETTER.findall(text))
        if n_fa > n_lat:
            assert align in ("justify", "right", "center"), \
                f"Persian block {align}: {text[:40]!r}"
        elif n_lat > n_fa:
            assert align in ("justify", "left", "center"), \
                f"Latin block {align}: {text[:40]!r}"


def test_align_book_html(tmp_path):
    result = extract_file(SAMPLES / "sample_align.pdf", tmp_path)
    html = render_book_html(result)
    # alignment is rendered as an inline text-align style on the
    # paragraph / heading / line element; check it against the text's
    # dominant script.
    elements = re.findall(
        r'<(?:div class="para"|p|h[123])([^>]*)>(.*?)</(?:div|p|h[123])>',
        html, re.S)
    assert elements, "no paragraphs rendered"
    for attrs, body in elements:
        m = re.search(r'text-align:\s*(\w+)', attrs)
        if not m:
            continue  # no explicit alignment (falls back to the CSS default)
        align = m.group(1)
        body_text = re.sub(r"<[^>]+>", "", body)
        n_fa = len(FA_LETTER.findall(body_text))
        n_lat = len(LAT_LETTER.findall(body_text))
        if n_fa > n_lat:
            assert align != "left", f"Persian left-aligned: {body_text[:40]!r}"
        elif n_lat > n_fa:
            assert align != "right", f"Latin right-aligned: {body_text[:40]!r}"


def test_align_docx(tmp_path):
    result = extract_file(SAMPLES / "sample_align.pdf", tmp_path)
    docx_path = write_document_docx(result, tmp_path)
    doc = Document(str(docx_path))
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    for para in doc.paragraphs:
        text = para.text
        if not text.strip():
            continue
        n_fa = len(FA_LETTER.findall(text))
        n_lat = len(LAT_LETTER.findall(text))
        align = para.alignment
        if n_fa > n_lat:
            assert align in (WD_ALIGN_PARAGRAPH.JUSTIFY,
                             WD_ALIGN_PARAGRAPH.RIGHT,
                             WD_ALIGN_PARAGRAPH.CENTER, None), \
                f"Persian para alignment {align}: {text[:40]!r}"
        elif n_lat > n_fa:
            assert align in (WD_ALIGN_PARAGRAPH.JUSTIFY,
                             WD_ALIGN_PARAGRAPH.LEFT,
                             WD_ALIGN_PARAGRAPH.CENTER, None), \
                f"Latin para alignment {align}: {text[:40]!r}"

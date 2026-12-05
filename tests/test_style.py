"""Style fidelity tests: per-block/per-line styles in the JSON and their
application in book.html.

PDF: alignment is detected from line geometry vs the text column
(left / center / right / justify), plus size / bold / italic / color from
the font runs. DOCX/EPUB/HTML: the source's native alignment and run
styles are kept instead of guessing from geometry.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from app.extract import extract_file
from app.render_book import render_book_html
from tests.make_samples import SAMPLES, get_font, make_style_pdf

STYLE_KEYS = {"font_size", "bold", "italic", "color", "align",
              "line_height", "space_before", "space_after"}


@pytest.fixture(scope="module")
def style_result(tmp_path_factory):
    sample = SAMPLES / "sample_style.pdf"
    if not sample.exists():
        make_style_pdf(get_font())
    out = tmp_path_factory.mktemp("style")
    return extract_file(sample, out)


def _text_blocks(result):
    return [b for p in result["pages"] for b in p["blocks"]
            if b.get("type") in ("text", "heading")]


def test_style_pdf_alignments(style_result):
    blocks = _text_blocks(style_result)
    # every text block carries a complete style object
    for b in blocks:
        assert set(b["style"]) == STYLE_KEYS, b
        assert b["style"]["space_before"] >= 0
        assert b["style"]["space_after"] >= 0
    by_text = {b["text"]: b["style"] for b in blocks}
    assert by_text["Left aligned line"]["align"] == "left"
    assert by_text["Centered line"]["align"] == "center"
    assert by_text["Centered line"]["font_size"] == 14.0
    assert by_text["خط راستچین"]["align"] == "right"  # ZWNJ is lost in the
    # visual->logical round-trip (pre-existing); the text itself matches.
    assert by_text["Bold line sample"]["bold"] is True
    assert by_text["Bold line sample"]["align"] == "left"
    color = by_text["Colored line sample"]["color"]
    assert color is not None and color.startswith("#cc"), color
    # the justified paragraph: all lines but the last span the full column
    just = [b for b in blocks if b["style"]["align"] == "justify"]
    assert len(just) == 1, [b["text"][:30] for b in blocks]
    para = just[0]
    assert "تشخیص تراز" in para["text"]
    assert para["style"]["font_size"] == 12.0
    assert para["style"]["line_height"] is not None
    assert 1.5 < para["style"]["line_height"] < 2.2
    # per-line styles: the last (short) line differs from the block align
    assert para.get("lines"), "justified paragraph should carry per-line styles"
    last = para["lines"][-1]
    assert last["style"]["align"] in ("right", "left")
    assert all("text" in ln and "style" in ln for ln in para["lines"])


def test_style_book_html_applies(style_result):
    html_doc = render_book_html(style_result)
    for probe in ("text-align:left", "text-align:center",
                  "text-align:right", "text-align:justify",
                  "font-weight:700", "color:#cc"):
        assert probe in html_doc, f"missing in book.html: {probe}"
    # the justified paragraph renders line by line with its own alignments
    assert 'class="para"' in html_doc
    assert 'class="line"' in html_doc


def test_style_docx_native(tmp_path):
    from docx import Document
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.shared import Pt

    doc = Document()
    h = doc.add_heading("عنوان وسط‌چین", level=1)
    h.alignment = WD_ALIGN_PARAGRAPH.CENTER
    p = doc.add_paragraph()
    p.alignment = WD_ALIGN_PARAGRAPH.JUSTIFY
    r = p.add_run("متن هم‌تراز با ")
    r.bold = True
    r.font.size = Pt(14)
    p.add_run("ادامه متن")
    path = tmp_path / "style.docx"
    doc.save(str(path))
    result = extract_file(path, tmp_path / "out")
    blocks = _text_blocks(result)
    assert len(blocks) == 2
    heading, para = blocks
    assert heading["style"]["align"] == "center"
    assert para["style"]["align"] == "justify"
    assert para["style"]["bold"] is True
    assert para["style"]["font_size"] == 14.0


def test_style_html_inline(tmp_path):
    html_doc = """<!DOCTYPE html><html lang="fa" dir="rtl"><head><meta charset="utf-8">
    </head><body>
    <h1 style="text-align:center">عنوان</h1>
    <p style="text-align:justify; color:#336699; line-height:1.8">متن <b>پررنگ</b> و ادامه</p>
    <p style="text-align:left">Left text</p>
    </body></html>"""
    path = tmp_path / "style.html"
    path.write_text(html_doc, encoding="utf-8")
    result = extract_file(path, tmp_path / "out")
    blocks = _text_blocks(result)
    assert len(blocks) == 3
    heading, para, left = blocks
    assert heading["style"]["align"] == "center"
    assert para["style"]["align"] == "justify"
    assert para["style"]["color"] == "#336699"
    assert para["style"]["bold"] is True
    assert para["style"]["line_height"] == 1.8
    assert left["style"]["align"] == "left"

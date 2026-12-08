"""Code-block extraction: a listing is a distinct block type whose text
is RAW (indentation preserved, no digit/math rewriting), so the Mini App
reader can offer it for copying while normal text stays protected.

Sources covered: Word (monospace runs / 'Code' style), Markdown/TXT
(fenced ``` blocks), HTML/EPUB (<pre> and standalone <code>), PDF
(monospace-font text runs grouped into blocks, indentation rebuilt
from geometry)."""

from __future__ import annotations

from pathlib import Path

import pymupdf
import pytest
from docx import Document
from docx.enum.style import WD_STYLE_TYPE

from app.extract import extract_file
from app.extract.paginate import paginate_blocks
from app.render_book import render_book_html
from app.render_docx import write_document_docx

CODE_TEXT = 'def hello():\n    return "hi"\nx = 2 * 3'


def _blocks(result: dict) -> list[dict]:
    return [b for p in result["pages"] for b in p["blocks"]]


def _code_blocks(result: dict) -> list[dict]:
    return [b for b in _blocks(result) if b["type"] == "code"]


# ---------------------------------------------------------------- DOCX

def test_docx_monospace_runs_are_one_code_block(tmp_path):
    """Consecutive Consolas paragraphs merge into one code block;
    indentation survives and '*' is NOT rewritten to '×'."""
    doc = Document()
    doc.add_paragraph("متن معمولی کتاب")
    for line in ('def hello():', '    return "hi"', "x = 2 * 3"):
        p = doc.add_paragraph()
        r = p.add_run(line)
        r.font.name = "Consolas"
    doc.add_paragraph("متن بعد از کد")
    path = tmp_path / "code.docx"
    doc.save(str(path))
    result = extract_file(path, tmp_path / "out")
    codes = _code_blocks(result)
    assert len(codes) == 1
    assert codes[0]["text"] == CODE_TEXT
    types = [b["type"] for b in _blocks(result)]
    assert types == ["text", "code", "text"]


def test_docx_code_style_paragraphs(tmp_path):
    """A paragraph styled 'Code' is a code block even without a
    monospace run font; its lines merge, indentation survives."""
    doc = Document()
    style = doc.styles.add_style("Code", WD_STYLE_TYPE.PARAGRAPH)
    style.font.name = "Consolas"
    for line in ("for i in range(3):", "    print(i)"):
        doc.add_paragraph(line, style="Code")
    path = tmp_path / "code-style.docx"
    doc.save(str(path))
    result = extract_file(path, tmp_path / "out")
    codes = _code_blocks(result)
    assert len(codes) == 1
    assert codes[0]["text"] == "for i in range(3):\n    print(i)"


def test_docx_barcode_style_is_not_code(tmp_path):
    """The style-name match is on whole words: a 'Barcode' style
    must NOT be detected as code, and normal text stays text."""
    doc = Document()
    style = doc.styles.add_style("Barcode", WD_STYLE_TYPE.PARAGRAPH)
    style.font.name = "Tahoma"  # NOT a mono font: only the name could
    # trigger detection, and 'Barcode' must not match 'code'.
    doc.add_paragraph("123456789", style="Barcode")
    doc.add_paragraph("متن معمولی")
    path = tmp_path / "barcode.docx"
    doc.save(str(path))
    result = extract_file(path, tmp_path / "out")
    assert _code_blocks(result) == []
    assert [b["type"] for b in _blocks(result)] == ["text", "text"]


# ---------------------------------------------------------------- MD / TXT

def test_markdown_fenced_block(tmp_path):
    """Fenced ``` blocks: raw text, indentation kept, language from
    the info string; normal text around them is untouched."""
    path = tmp_path / "code.md"
    path.write_text(
        "# فصل ۱\n\nمتن\n\n```python\ndef f():\n    return 42\n```\n\nبعد\n",
        encoding="utf-8")
    result = extract_file(path, tmp_path / "out")
    codes = _code_blocks(result)
    assert len(codes) == 1
    assert codes[0]["text"] == "def f():\n    return 42"
    assert codes[0].get("language") == "python"
    assert [b["type"] for b in _blocks(result)] == [
        "heading", "text", "code", "text"]


def test_txt_fenced_block_without_language(tmp_path):
    path = tmp_path / "code.txt"
    path.write_text("متن\n\n```\nline1\n  indented\n```\n", encoding="utf-8")
    result = extract_file(path, tmp_path / "out")
    codes = _code_blocks(result)
    assert len(codes) == 1
    assert codes[0]["text"] == "line1\n  indented"
    assert "language" not in codes[0]


# ---------------------------------------------------------------- HTML

def test_html_pre_block(tmp_path):
    """A <pre> listing is a code block with raw text; inline <code>
    inside a paragraph stays inline (no separate block, no double
    counting)."""
    path = tmp_path / "code.html"
    path.write_text(
        "<html><body><p>Use <code>print()</code> here.</p>"
        "<pre>line1\n  indented\nline3</pre><p>بعد</p></body></html>",
        encoding="utf-8")
    result = extract_file(path, tmp_path / "out")
    codes = _code_blocks(result)
    assert len(codes) == 1
    assert codes[0]["text"] == "line1\n  indented\nline3"
    texts = [b for b in _blocks(result) if b["type"] == "text"]
    assert any("print()" in b["text"] for b in texts)
    assert sum(b["text"].count("print()") for b in texts) == 1


# ---------------------------------------------------------------- PDF

def test_pdf_courier_lines_are_one_code_block(tmp_path):
    """Monospace (Courier) PDF lines group into one code block;
    indentation is rebuilt from geometry and '*' stays '*'."""
    pdf_path = tmp_path / "code.pdf"
    doc = pymupdf.open()
    page = doc.new_page(width=595, height=842)
    page.insert_text((72, 100), "This is normal body text.",
                     fontname="helv", fontsize=11)
    page.insert_text((72, 140), "def hello():", fontname="cour", fontsize=11)
    # Courier advance is 0.6 * 11 = 6.6 pt: 4 spaces = 26.4 pt.
    page.insert_text((72 + 26.4, 155), 'return "hi"',
                     fontname="cour", fontsize=11)
    page.insert_text((72, 170), "x = 2 * 3", fontname="cour", fontsize=11)
    page.insert_text((72, 200), "Back to normal text.",
                     fontname="helv", fontsize=11)
    doc.save(str(pdf_path))
    result = extract_file(pdf_path, tmp_path / "out")
    codes = _code_blocks(result)
    assert len(codes) == 1
    assert codes[0]["text"] == CODE_TEXT
    assert [b["type"] for b in _blocks(result)] == [
        "text", "code", "text"]


def test_pdf_mixed_line_stays_text(tmp_path):
    """A paragraph line that only quotes a mono snippet (most of the
    line in a proportional font) stays a text block, not code."""
    pdf_path = tmp_path / "mixed.pdf"
    doc = pymupdf.open()
    page = doc.new_page(width=595, height=842)
    page.insert_text((72, 100), "Use the print() function here.",
                     fontname="helv", fontsize=11)
    doc.save(str(pdf_path))
    result = extract_file(pdf_path, tmp_path / "out")
    assert _code_blocks(result) == []


# ---------------------------------------------------------------- plumbing

def test_paginate_keeps_code_block_whole():
    """A code block is never split mid-text and counts as content
    for the page budget (like a text block)."""
    blocks = [
        {"type": "text", "text": "x" * 2700},
        {"type": "code", "text": "line1\nline2\nline3", "lang": "en"},
        {"type": "text", "text": "after"},
    ]
    pages = paginate_blocks(blocks)
    code_pages = [p for p in pages
                  if any(b["type"] == "code" for b in p["blocks"])]
    assert len(code_pages) == 1
    code_blk = [b for b in code_pages[0]["blocks"]
                if b["type"] == "code"][0]
    assert code_blk["text"] == "line1\nline2\nline3"
    # a page holding only a code block is not an empty page
    assert paginate_blocks(
        [{"type": "code", "text": "x = 1", "lang": "en"}])[0]["blocks"]


def test_render_book_renders_code_block():
    """book.html shows a code block as <pre class="code"> with the
    raw text escaped (and no other block type changes)."""
    result = {
        "filename": "کتاب آزمون", "filetype": "md",
        "pages": [{"page": 1, "blocks": [
            {"type": "text", "text": "متن", "style": {}},
            {"type": "code", "text": 'a < b and "x"',
             "lang": "en", "language": "python"},
        ]}],
        "images": [],
        "stats": {"pages": 1, "words": 5, "images": 0, "tables": 0},
    }
    html = render_book_html(result)
    assert '<pre class="code" dir="ltr"' in html
    assert "a &lt; b and &quot;x&quot;" in html
    assert "<p" in html


def test_render_docx_keeps_code_block(tmp_path):
    """The .docx download keeps code lines (monospace paragraphs),
    in order, with indentation."""
    result = {
        "filename": "کتاب آزمون", "filetype": "md",
        "pages": [{"page": 1, "blocks": [
            {"type": "text", "text": "متن", "style": {}},
            {"type": "code", "text": CODE_TEXT, "lang": "en"},
        ]}],
        "images": [],
        "stats": {"pages": 1, "words": 5, "images": 0, "tables": 0},
    }
    out = write_document_docx(result, tmp_path)
    assert out.exists()
    doc = Document(str(out))
    texts = [p.text for p in doc.paragraphs]
    assert 'def hello():' in texts
    assert '    return "hi"' in texts
    assert "x = 2 * 3" in texts
    mono = [p for p in doc.paragraphs
            if p.text.strip() and any(
                r.font.name == "Consolas" for r in p.runs if r.text)]
    assert len(mono) == 3

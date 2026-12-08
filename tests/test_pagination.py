"""Logical pagination (Mini App Phase 2.1): Word page breaks, chapter
boundaries and the ~2800-char budget — block-level only, never mid-text."""

from __future__ import annotations

from pathlib import Path

import pytest
from docx import Document
from docx.oxml.ns import qn
from docx.oxml import OxmlElement

from app.extract import extract_file
from app.extract.paginate import paginate_blocks


def _block(kind, text="", **kw):
    b = {"type": kind, "text": text, "page": 1}
    b.update(kw)
    return b


def _heading(text, level=1):
    return _block("heading", text, level=level)


def _text(text):
    return _block("text", text)


def test_paginate_sample_shape():
    """Title + chapter 1 on page 1, chapter 2 on page 2."""
    blocks = [_heading("کتاب نمونه", level=1),
              _heading("فصل ۱: بهداشت فردی"),
              _text("متن فصل یک " * 20),
              _text("متن بیشتر " * 20),
              _heading("فصل ۲: پوست"),
              _text("متن فصل دو " * 20)]
    pages = paginate_blocks(blocks)
    assert len(pages) == 2
    assert pages[0]["page"] == 1 and pages[1]["page"] == 2
    assert [b.get("text") for b in pages[0]["blocks"]][1] == "فصل ۱: بهداشت فردی"
    assert pages[1]["blocks"][0].get("text") == "فصل ۲: پوست"
    # every block carries its page
    assert all(b["page"] == 1 for b in pages[0]["blocks"])
    assert all(b["page"] == 2 for b in pages[1]["blocks"])


def test_paginate_char_budget_never_splits_a_block():
    long_para = "کلمه " * 600  # ~3000 chars: one block, over budget alone
    short = "کوتاه"
    pages = paginate_blocks([_text(short), _text(long_para), _text(short)])
    # long block stays whole on its own page; nothing is cut mid-text
    assert len(pages) == 3
    assert pages[1]["blocks"][0]["text"] == long_para
    assert pages[2]["blocks"][0]["text"] == short


def test_paginate_explicit_break_and_table_whole():
    table = {"type": "table", "rows": [["الف", "ب"], ["۱", "۲"]], "page": 1}
    blocks = [_text("اول"), _block("text", "دوم", page_break_before=True), table]
    pages = paginate_blocks(blocks)
    assert len(pages) == 2
    assert pages[1]["blocks"][0]["text"] == "دوم"
    # the table is not split across pages
    assert pages[1]["blocks"][1] is table or pages[1]["blocks"][1]["rows"] == table["rows"]
    assert sum(1 for p in pages for b in p["blocks"]
               if b["type"] == "table") == 1


def test_paginate_empty_is_one_page():
    assert paginate_blocks([]) == [{"page": 1, "blocks": []}]


def _make_docx(path: Path, with_break: bool = False) -> None:
    doc = Document()
    doc.add_heading("کتاب نمونه: مراقبت پوست و ناخن", level=0)  # Title
    doc.add_heading("فصل ۱: بهداشت فردی", level=1)
    doc.add_paragraph("بهداشت فردی یعنی رعایت نظافت بدن. " * 10)
    if with_break:
        # an empty paragraph holding only an explicit page break, between
        # the two chapter-1 paragraphs
        p = doc.add_paragraph()
        run = p.add_run()
        br = OxmlElement("w:br")
        br.set(qn("w:type"), "page")
        run._r.append(br)
    doc.add_paragraph("بیماری ایدز به سیستم دفاعی بدن حمله می‌کند. " * 10)
    doc.add_heading("فصل ۲: پوست", level=1)
    doc.add_paragraph("پوست از سه لایه تشکیل شده است. " * 10)
    doc.save(str(path))


def test_paginate_dars_and_numbered_chapter_starts():
    """درس and numbered level-1 headings open a new reader page too,
    not only فصل headings."""
    blocks = [_heading("کتاب نمونه", level=1),
              _heading("درس اول: آشنایی"),
              _text("متن درس یک " * 20),
              _heading("درس دوم: بهداشت"),
              _text("متن درس دو " * 20)]
    pages = paginate_blocks(blocks)
    assert len(pages) == 2
    assert pages[1]["blocks"][0].get("text") == "درس دوم: بهداشت"

    blocks = [_heading("کتاب نمونه", level=1),
              _heading("۱. آشنایی با ناخن"),
              _text("متن " * 20),
              _heading("۲. بهداشت"),
              _text("متن " * 20)]
    pages = paginate_blocks(blocks)
    assert len(pages) == 2
    assert pages[1]["blocks"][0].get("text") == "۲. بهداشت"


def test_extract_docx_sample_two_pages(tmp_path):
    """The Mini App sample book: 2 reader pages, 2 chapters."""
    src = tmp_path / "sample-book.docx"
    _make_docx(src)
    result = extract_file(src, tmp_path)
    assert len(result["pages"]) == 2
    assert result["stats"]["pages"] == 2
    assert result["pages"][0]["blocks"][1]["text"] == "فصل ۱: بهداشت فردی"
    assert result["pages"][1]["blocks"][0]["text"] == "فصل ۲: پوست"
    from app.concepts import split_chapters
    chapters = split_chapters(result)
    assert len(chapters) == 2
    assert chapters[0]["start_page"] == 1
    assert chapters[1]["start_page"] == 2


def test_extract_docx_explicit_page_break(tmp_path):
    src = tmp_path / "break.docx"
    _make_docx(src, with_break=True)
    result = extract_file(src, tmp_path)
    # page 1: title + chapter 1 + first paragraph; the explicit break
    # opens page 2 (second paragraph); chapter 2 opens page 3.
    assert len(result["pages"]) == 3
    assert result["pages"][1]["blocks"][0]["text"].startswith("بیماری ایدز")
    assert result["pages"][2]["blocks"][0]["text"] == "فصل ۲: پوست"


def test_extract_docx_page_break_before(tmp_path):
    src = tmp_path / "pb-before.docx"
    doc = Document()
    doc.add_paragraph("صفحهٔ اول")
    p = doc.add_paragraph("صفحهٔ دوم")
    p.paragraph_format.page_break_before = True
    doc.save(str(src))
    result = extract_file(src, tmp_path)
    assert len(result["pages"]) == 2
    assert result["pages"][1]["blocks"][0]["text"] == "صفحهٔ دوم"


def test_extract_text_md_chapters_and_budget(tmp_path):
    md = tmp_path / "book.md"
    md.write_text(
        "# کتاب نمونه\n\n# فصل ۱: بهداشت فردی\n\n" + "متن فصل یک. " * 100 +
        "\n\n# فصل ۲: پوست\n\n" + "متن فصل دو. " * 100,
        encoding="utf-8")
    result = extract_file(md, tmp_path)
    assert len(result["pages"]) == 2
    assert result["pages"][1]["blocks"][0]["text"] == "فصل ۲: پوست"


def test_extract_text_txt_budget_only(tmp_path):
    txt = tmp_path / "book.txt"
    paras = [" ".join(["متن"] * 50) for _ in range(30)]  # ~250 chars each
    txt.write_text("\n\n".join(paras), encoding="utf-8")
    result = extract_file(txt, tmp_path)
    assert len(result["pages"]) >= 3
    # no block was split: every paragraph survives whole on some page
    got = [b["text"] for p in result["pages"] for b in p["blocks"]]
    assert len(got) == 30
    assert all(g == paras[i] for i, g in enumerate(got))

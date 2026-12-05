"""Acceptance test: the real 120-page Persian textbook.

File: ~/workspace/user/files/G04_Ejtemai4_____________________.pdf_0_wtxe.pdf
(مطالعات اجتماعی چهارم دبستان — Adobe InDesign output, real text layer,
~1100 image objects incl. masks per pdfimages.)

Checks: all 120 pages extracted, text present on (nearly) every page,
real images extracted (masks excluded), known phrases readable after
normalization, strict pagination, and book.html renders 120 sections with
images on the right pages.

The book is extracted ONCE (module-scoped fixture) and shared by both
tests — a full extraction takes ~1-2 minutes.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from app.extract import extract_file
from app.render_book import render_book_html

BOOK = Path("/home/hatch/workspace/user/files/G04_Ejtemai4_____________________.pdf_0_wtxe.pdf")


@pytest.fixture(scope="module")
def book(tmp_path_factory):
    out = tmp_path_factory.mktemp("book")
    return extract_file(BOOK, out), out


def _text_of(result: dict) -> str:
    parts = []
    for page in result["pages"]:
        for b in page["blocks"]:
            if "text" in b:
                parts.append(b["text"])
            if b.get("type") == "table":
                for row in b["rows"]:
                    parts.extend(row)
    return "\n".join(parts)


def test_book_extraction(book, capsys):
    result, tmp_path = book
    stats = result["stats"]
    print(f"\nBOOK: pages={stats['pages']} words={stats['words']} "
          f"images={stats['images']} tables={stats['tables']} "
          f"skipped_masks={stats.get('images_skipped_masks')} "
          f"skipped_tiny={stats.get('images_skipped_tiny')}")
    assert stats["pages"] == 120
    assert stats["words"] > 10_000, stats
    assert stats["images"] > 50, stats  # real pictures, masks excluded
    # strict pagination
    assert [p["page"] for p in result["pages"]] == list(range(1, 121))
    for p in result["pages"]:
        for b in p["blocks"]:
            assert b["page"] == p["page"]
    # text on (nearly) every page
    empty = [p["page"] for p in result["pages"]
             if not any("text" in b for b in p["blocks"])]
    print("pages without text blocks:", empty)
    assert len(empty) <= 5, empty
    # known phrases, readable after normalization (tatweel stripped).
    # NOTE: the book's basmala carries a shadda on the SECOND lam: «بسم اللّه».
    text = _text_of(result)
    for phrase in ("مطالعات", "اجتماعی", "چهارم دبستان",
                   "وزارت آموزش و پرورش", "بسم اللّه"):
        assert phrase in text, f"phrase missing: {phrase}"
    # no tatweel left in the output
    assert "ـ" not in text
    # no visual-order (reversed) day names left in tables
    for bad in ("هبنشود", "هبنشجنپ", "هبنشراهچ", "هعمج"):
        assert bad not in text, f"reversed word left: {bad}"
    # images: original bytes kept, no inflated PNGs of JPEGs
    fmts = {im["format"] for im in result["images"]}
    print("image formats:", fmts)
    assert "jpeg" in fmts
    for im in result["images"]:
        assert (tmp_path / "images" / im["filename"]).exists()
    # no orphaned / empty files (a failed JPX->PNG conversion used to
    # leave a 0-byte file behind)
    on_disk = {p.name for p in (tmp_path / "images").iterdir()}
    assert on_disk == {im["filename"] for im in result["images"]}, \
        f"orphan files: {sorted(on_disk - {im['filename'] for im in result['images']})}"
    for p in (tmp_path / "images").iterdir():
        assert p.stat().st_size > 0, f"empty image file: {p.name}"
    # every image file is referenced from at least one page
    referenced = {b["image_id"] for p in result["pages"] for b in p["blocks"]
                  if b.get("type") == "image" and b.get("image_id")}
    assert referenced == {im["id"] for im in result["images"]}
    # style fidelity: every text/heading block carries a complete style
    style_keys = {"font_size", "bold", "italic", "color", "align",
                  "line_height", "space_before", "space_after"}
    text_blocks = [b for p in result["pages"] for b in p["blocks"]
                   if b.get("type") in ("text", "heading")]
    assert text_blocks
    for b in text_blocks:
        assert set(b.get("style", {})) == style_keys, b
        assert b["style"]["align"] in ("right", "left", "center", "justify")
    # known centered heading on the title page
    title_headings = [b for b in result["pages"][0]["blocks"]
                      if b.get("type") == "heading"]
    assert title_headings, "no headings on page 1"
    assert any(b["text"] == "مطالعات" and b["style"]["align"] == "center"
               for b in title_headings), title_headings
    # body paragraphs are justified (InDesign layout) — e.g. page 5
    page5_text = [b for b in result["pages"][4]["blocks"]
                  if b.get("type") == "text"]
    assert page5_text
    assert any(b["style"]["align"] == "justify" for b in page5_text), \
        [b["style"]["align"] for b in page5_text]
    aligns = {b["style"]["align"] for b in text_blocks}
    print("book aligns:", sorted(aligns))
    assert {"right", "center", "justify"} <= aligns, aligns


def test_book_precision(book):
    """Precision quality pass (2026-12-05): the user reported poor
    output in MANY places — chart labels leaking as scattered text,
    doubled letters/page numbers, a rainfall table and a savings table
    to verify. All assertions are ground truth from the PDF's raw
    characters, not from the old output."""
    result, _tmp_path = book
    stats = result["stats"]
    # phantom tables (a bar chart's gridlines read as a table) are
    # gone: 29 reported before the fix, 23 real tables after it
    assert stats["tables"] == 23, stats
    assert stats["labels_on_images"] >= 700, stats
    text = _text_of(result)

    # double-struck text: no doubled heading, no doubled page numbers
    for bad in ("سسففرریی", "ببهه", "تتخختت",
                "۲۹۲۹", "۵۳۵۳", "۶۳۶۳", "۸۵۸۵", "۵۵۵۵"):
        assert bad not in text, f"doubled text left: {bad}"
    assert "سفری به تخت جمشید" in text
    # no cell holds a doubled lone zero («۰» drawn twice -> «۰\n۰»)
    for p in result["pages"]:
        for b in p["blocks"]:
            assert "۰\n۰" not in b.get("text", ""), (p["page"], b)
            if b.get("type") == "table":
                for row in b["rows"]:
                    for cell in row:
                        assert "۰\n۰" not in cell, (p["page"], row)

    # rainfall table (page 90): all 12 months, values correctly aligned
    p90 = result["pages"][89]
    rain = [b for b in p90["blocks"] if b.get("type") == "table"]
    assert len(rain) == 1, rain
    assert rain[0]["rows"][0] == ["ماه\u200cهای\u200cسال", "فروردین",
                                  "اردیبهشت", "خرداد", "تیر", "مرداد",
                                  "شهریور", "مهر", "آبان", "آذر", "دی",
                                  "بهمن", "اسفند"]
    assert rain[0]["rows"][1] == ["میلی\u200cمتر", "۱۳", "۵", "۰", "۰",
                                  "۰", "۰", "۰", "۳", "۷", "۷", "۱۱",
                                  "۱۲"]
    # the rainfall chart itself renders as a vector image (it was
    # vetoed by the phantom table before) with its labels as overlays
    assert any(b.get("type") == "image" and b.get("vector")
               for b in p90["blocks"]), p90["blocks"]
    p90_overlays = {b["text"] for b in p90["blocks"] if b.get("overlay_on")}
    assert {"۳۰", "۲۰", "۱۰", "۰", "فروردین", "اسفند"} <= p90_overlays, \
        p90_overlays

    # map page (page 24): the 9 map numbers are overlays on the map
    # image, not scattered flow paragraphs
    p24 = result["pages"][23]
    p24_overlays = [b for b in p24["blocks"] if b.get("overlay_on")]
    digits = {b["text"].strip("()") for b in p24_overlays}
    assert {"۱", "۲", "۳", "۴", "۵", "۶", "۷", "۸", "۹"} <= digits, digits
    p24_flow = [b["text"] for b in p24["blocks"]
                if b.get("type") in ("text", "heading")
                and not b.get("overlay_on")]
    assert not any(len(t.strip("()")) == 1 and t.strip("()") in "۱۲۳۴۵۶۷۸۹"
                   for t in p24_flow), p24_flow

    # savings table (page 21): week 6 cost ۷٬۵۰۰ / savings ۱۷٬۵۰۰
    # (25000−7500=17500), week 5 savings ۰, no 7th week
    p21 = result["pages"][20]
    savings = [b for b in p21["blocks"] if b.get("type") == "table"]
    assert len(savings) == 1, savings
    rows = savings[0]["rows"]
    assert len(rows) == 9, rows  # header + 6 weeks + extra income + total
    assert rows[6] == ["هفته\u200cی ششم", "۲۵,۰۰۰ تومان", "۷,۵۰۰ تومان",
                       "۱۷,۵۰۰ تومان"], rows[6]
    assert rows[5][3] == "۰", rows[5]
    assert rows[7] == ["درآمد چیدن سیب از باغ", "۵۰,۰۰۰ تومان", "۰",
                       "۵۰,۰۰۰ تومان"], rows[7]
    assert rows[8] == ["جمع", "۲۰۰,۰۰۰ تومان", "۸۲,۵۰۰ تومان",
                       "۱۱۷,۵۰۰ تومان"], rows[8]


def test_book_html(book):
    result, tmp_path = book
    html_doc = render_book_html(result)
    assert html_doc.count('<section class="page"') == 120
    assert "صفحهٔ 1" in html_doc and "صفحهٔ 120" in html_doc
    assert "مطالعات" in html_doc
    # the book's styles are applied: centered title headings, justified body
    assert "text-align:center" in html_doc
    assert "text-align:justify" in html_doc
    assert "text-align:right" in html_doc
    # every referenced image file exists under images/
    refs = set(re.findall(r'src="images/([^"]+)"', html_doc))
    assert refs, "no image refs in book.html"
    for name in refs:
        assert (tmp_path / "images" / name).exists(), f"missing image {name}"
    (tmp_path / "book.html").write_text(html_doc, encoding="utf-8")
    print(f"\nbook.html: {len(html_doc):,} chars, {len(refs)} images referenced")

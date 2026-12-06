"""Tests for chapter splitting + concept candidates (no AI).

The real G04 fixture (~/workspace/doc-extractor-qc/result5.json) pins
the 6 chapters; small synthetic results pin the edge cases.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.concepts import (
    chapter_page_texts,
    chapter_text,
    extract_candidates,
    normalize_term,
    split_chapters,
)

QC_RESULT = Path("/home/hatch/workspace/doc-extractor-qc/result5.json")


def _block(kind, text, **kw):
    block = {"type": kind, "text": text, "page": 1}
    block.update(kw)
    return block


def _result(pages):
    """pages: list of (page_no, [blocks])."""
    return {"filename": "book.pdf",
            "pages": [{"page": n, "blocks": bs} for n, bs in pages]}


def test_normalize_term():
    assert normalize_term("محلّه‌ی ما") == "محله ی ما"
    assert normalize_term("اوّل") == "اول"
    assert normalize_term("  نقشه   ") == "نقشه"


def test_split_chapters_synthetic():
    result = _result([
        (1, [_block("heading", "فهرست")]),
        (2, [_block("heading", "فصل اوّل: محلّه‌ی ما"),
             _block("text", "متن فصل اول")]),
        (3, [_block("heading", "فصل اوّل: محلّه‌ی ما")]),  # TOC repeat? no: body repeat
        (5, [_block("heading", "فصل دوم: شهر من")]),
        (9, [_block("text", "پایان")]),
    ])
    chapters = split_chapters(result)
    assert [c["title"] for c in chapters] == [
        "فصل اوّل: محلّه‌ی ما", "فصل دوم: شهر من"]
    assert chapters[0]["start_page"] == 2
    assert chapters[0]["end_page"] == 4
    assert chapters[1]["start_page"] == 5
    assert chapters[1]["end_page"] == 9


def test_split_chapters_toc_pages_skipped():
    result = _result([
        (1, [_block("heading", "فهرست"),
             _block("heading", "فصل اوّل: محلّه‌ی ما"),
             _block("heading", "فصل دوم: شهر من")]),
        (4, [_block("heading", "فصل اوّل: محلّه‌ی ما")]),
        (8, [_block("heading", "فصل دوم: شهر من")]),
    ])
    chapters = split_chapters(result)
    assert [c["start_page"] for c in chapters] == [4, 8]


def test_split_chapters_no_fasl_is_one_unit():
    result = _result([
        (1, [_block("text", "hello")]),
        (2, [_block("text", "world")]),
    ])
    chapters = split_chapters(result)
    assert len(chapters) == 1
    assert chapters[0]["start_page"] == 1
    assert chapters[0]["end_page"] == 2


def test_split_chapters_empty():
    assert split_chapters({"pages": []}) == []


def test_chapter_text_has_page_markers():
    result = _result([
        (2, [_block("heading", "فصل اوّل: الف"),
             _block("text", "متن اول")]),
        (3, [_block("text", "متن دوم"),
             _block("table", "", rows=[["a", "b"], ["۱", "۲"]])]),
    ])
    chapter = split_chapters(result)[0]
    text = chapter_text(result, chapter)
    assert "===== Page 2 =====" in text
    assert "===== Page 3 =====" in text
    assert "متن اول" in text and "a | b" in text


def test_chapter_page_texts():
    result = _result([
        (2, [_block("heading", "فصل اوّل: الف"),
             _block("text", "متن اول")]),
        (3, [_block("text", "متن دوم")]),
    ])
    chapter = split_chapters(result)[0]
    texts = chapter_page_texts(result, chapter)
    assert texts[2] == "فصل اوّل: الف\nمتن اول"
    assert texts[3] == "متن دوم"


def test_candidates_short_headings_and_bold():
    style_bold = {"font_size": 14, "bold": True, "italic": False,
                  "color": "#000", "align": "right", "line_height": 1.5,
                  "space_before": 0, "space_after": 0}
    result = _result([
        (2, [_block("heading", "فصل اوّل: محلّه‌ی ما"),
             _block("heading", "نقشه‌ی محلّه‌ی ما"),
             _block("heading", "این یک سرتیتر خیلی خیلی خیلی خیلی خیلی خیلی خیلی خیلی طولانی است"),
             _block("text", "راهنمای نقشه مهم است", style=style_bold),
             _block("text", "متن عادی بدون بولد"),
             _block("text", "نقشه", lines=[
                 {"text": "نقشه", "style": style_bold},
                 {"text": "ادامه", "style": {**style_bold, "bold": False}},
             ])]),
    ])
    chapter = split_chapters(result)[0]
    cands = extract_candidates(result, chapter)
    assert "نقشه‌ی محلّه‌ی ما" in cands
    assert "راهنمای نقشه مهم است" in cands
    assert "نقشه" in cands
    # chapter heading itself is not a candidate; long headings are not
    assert "فصل اوّل: محلّه‌ی ما" not in cands
    assert not any("طولانی" in c for c in cands)
    # dedup: «نقشه» once
    assert cands.count("نقشه") == 1


@pytest.mark.skipif(not QC_RESULT.exists(), reason="QC fixture missing")
def test_g04_real_book_six_chapters():
    result = json.loads(QC_RESULT.read_text(encoding="utf-8"))
    chapters = split_chapters(result)
    assert len(chapters) == 6, [c["title"] for c in chapters]
    assert chapters[0]["title"].startswith("فصل اول")
    assert [c["start_page"] for c in chapters] == [10, 32, 46, 60, 82, 108]
    assert [c["end_page"] for c in chapters] == [31, 45, 59, 81, 107, 120]
    # candidates: plenty of short headings + bold first-lines in chapter 1
    cands = extract_candidates(result, chapters[0])
    assert len(cands) >= 40, len(cands)
    for term in ("نقشه‌ی محلّه‌ی ما", "راهنمای نقشه"):
        assert any(normalize_term(c) == normalize_term(term)
                   for c in cands), term
    # «استان‌های ایران» is a heading on PDF page 35 — chapter 2
    cands2 = extract_candidates(result, chapters[1])
    assert any(normalize_term(c) == normalize_term("استان‌های ایران")
               for c in cands2)
    total_words = sum(len(chapter_text(result, c).split())
                      for c in chapters)
    assert total_words > 10_000

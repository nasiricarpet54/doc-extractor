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


def test_split_chapters_bold_text_fasl_headings():
    """Word books that never used a Heading style: bold short فصل
    lines still split the book (the docx promotion's safety net)."""
    bold = {"style": {"bold": True}}
    result = _result([
        (1, [_block("heading", "کتاب نمونه"),
             _block("text", "فصل اول: بهداشت فردی", **bold),
             _block("text", "متن فصل اول")]),
        (2, [_block("text", "فصل دوم: پوست", **bold),
             _block("text", "متن فصل دوم")]),
    ])
    chapters = split_chapters(result)
    assert [c["title"] for c in chapters] == [
        "فصل اول: بهداشت فردی", "فصل دوم: پوست"]
    assert [c["start_page"] for c in chapters] == [1, 2]
    assert chapters[0]["source"] == "body-فصل"


def test_split_chapters_dars_and_bakhsh_fallback():
    """A book organized by lessons/sections instead of فصل: درس (then
    بخش) headings are the chapters."""
    result = _result([
        (1, [_block("heading", "درس اول: آشنایی با ناخن"),
             _block("text", "متن")]),
        (2, [_block("heading", "درس دوم: بهداشت"),
             _block("text", "متن")]),
    ])
    chapters = split_chapters(result)
    assert [c["title"] for c in chapters] == [
        "درس اول: آشنایی با ناخن", "درس دوم: بهداشت"]
    assert chapters[0]["source"] == "body-درس"

    result = _result([
        (1, [_block("heading", "بخش اول: مبانی"),
             _block("text", "متن")]),
        (2, [_block("heading", "بخش دوم: کاربرد"),
             _block("text", "متن")]),
    ])
    chapters = split_chapters(result)
    assert [c["title"] for c in chapters] == ["بخش اول: مبانی", "بخش دوم: کاربرد"]
    assert chapters[0]["source"] == "body-بخش"


def test_split_chapters_numbered_headings_need_sequence():
    result = _result([
        (1, [_block("heading", "۱. آشنایی با ناخن"),
             _block("text", "متن")]),
        (2, [_block("heading", "۲. بهداشت و ایمنی"),
             _block("text", "متن")]),
    ])
    chapters = split_chapters(result)
    assert [c["title"] for c in chapters] == [
        "۱. آشنایی با ناخن", "۲. بهداشت و ایمنی"]
    assert chapters[0]["source"] == "body-شماره"

    # a gap breaks the sequence: no numbered chapters, one unit
    result = _result([
        (1, [_block("heading", "۱. آشنایی با ناخن")]),
        (2, [_block("heading", "۳. بهداشت")]),
    ])
    assert len(split_chapters(result)) == 1


def test_split_chapters_fasl_wins_over_dars():
    result = _result([
        (1, [_block("heading", "فصل اول: مبانی"),
             _block("heading", "درس اول: آشنایی"),
             _block("text", "متن")]),
        (2, [_block("heading", "فصل دوم: کاربرد"),
             _block("heading", "درس دوم: بهداشت"),
             _block("text", "متن")]),
    ])
    chapters = split_chapters(result)
    assert [c["title"] for c in chapters] == ["فصل اول: مبانی", "فصل دوم: کاربرد"]


def test_split_chapters_toc_chapter_lines_with_anchors():
    """TOC lists chapters («فصل X: title ..... N»); body headings are
    plain titles. Anchors confirm the printed numbers."""
    result = _result([
        (1, [_block("heading", "فهرست"),
             _block("text", "فصل اول: بهداشت فردی ..... ۲"),
             _block("text", "فصل دوم: پوست ..... ۳")]),
        (2, [_block("heading", "بهداشت فردی"),
             _block("text", "متن")]),
        (3, [_block("heading", "پوست"),
             _block("text", "متن")]),
    ])
    chapters = split_chapters(result)
    assert [c["title"] for c in chapters] == [
        "فصل اول: بهداشت فردی", "فصل دوم: پوست"]
    assert [c["start_page"] for c in chapters] == [2, 3]
    assert [c["printed_page"] for c in chapters] == [2, 3]
    assert chapters[0]["source"] == "toc-chapters"


def test_split_chapters_toc_chapter_lines_without_anchors_is_nothing():
    """TOC chapter lines with no matching body headings yield no TOC
    rather than a wrong one."""
    result = _result([
        (1, [_block("heading", "فهرست"),
             _block("text", "فصل اول: بهداشت فردی ..... ۲"),
             _block("text", "فصل دوم: پوست ..... ۳")]),
        (2, [_block("heading", "آشنایی با ابزار"),
             _block("text", "متن")]),
        (3, [_block("heading", "ایمنی در کار"),
             _block("text", "متن")]),
    ])
    chapters = split_chapters(result)
    assert len(chapters) == 1  # single-unit fallback, no invented TOC
    assert chapters[0]["source"] == "single"


def test_split_chapters_fehrest_mataleb_text_page_skipped():
    """A «فهرست مطالب» page set as plain text is still a TOC page:
    its فصل lines are the contents list, not chapter starts."""
    result = _result([
        (1, [_block("text", "فهرست مطالب"),
             _block("heading", "فصل اول: بهداشت فردی"),
             _block("heading", "فصل دوم: پوست")]),
        (2, [_block("heading", "فصل اول: بهداشت فردی"),
             _block("text", "متن")]),
        (3, [_block("heading", "فصل دوم: پوست"),
             _block("text", "متن")]),
    ])
    chapters = split_chapters(result)
    assert [c["start_page"] for c in chapters] == [2, 3]


MINIAPP_SAMPLE_BOOK = Path(
    "/home/hatch/workspace/miniapp-phase0/test-files/sample-book.docx")


@pytest.mark.skipif(not MINIAPP_SAMPLE_BOOK.exists(),
                    reason="miniapp sample book missing")
def test_split_chapters_miniapp_sample_book_two_chapters(tmp_path):
    """The Mini App sample book still yields its 2 chapters."""
    from app.extract import extract_file
    result = extract_file(MINIAPP_SAMPLE_BOOK, tmp_path)
    chapters = split_chapters(result)
    assert len(chapters) == 2
    assert [c["start_page"] for c in chapters] == [1, 2]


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

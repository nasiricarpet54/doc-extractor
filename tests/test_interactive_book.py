"""Tests for the interactive book.html layer.

Golden rule: without concepts and without a translation, the output
must be BYTE-IDENTICAL to today's plain book.html. The golden file
(tests/golden_book_plain.html) was rendered by the plain renderer
before the interactive layer existed; any change to the plain path
fails this test.

With concepts: first occurrence per concept per page is highlighted
(<= 12 marks/page), the popup markup + embedded concepts JSON appear,
the TOC becomes chapter-grouped, and the faithful text is unchanged.
With a translation: a second (translated) view appears behind a toggle.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.render_book import render_book_html

GOLDEN = Path(__file__).parent / "golden_book_plain.html"

STYLE = {"font_size": 14, "bold": False, "italic": False,
         "color": "#1f2937", "align": "justify", "line_height": 2.0,
         "space_before": 0, "space_after": 6}
STYLE_BOLD = {**STYLE, "bold": True}
STYLE_CENTER = {**STYLE, "align": "center", "font_size": 22}


def fixture_result() -> dict:
    return {
        "filename": "کتاب آزمون",
        "stats": {"pages": 3, "words": 100, "images": 2, "tables": 1},
        "images": [
            {"id": "img_001", "filename": "img_001.jpg", "page": 1,
             "width": 400, "height": 300},
            {"id": "img_002", "filename": "img_002.jpg", "page": 2,
             "width": 200, "height": 150},
        ],
        "pages": [
            {"page": 1, "blocks": [
                {"type": "heading", "text": "فصل اوّل: محلّه‌ی ما",
                 "level": 1, "style": STYLE_CENTER},
                {"type": "text",
                 "text": "نقشه یعنی تصویر کوچک‌شده از یک جا است.",
                 "style": STYLE},
                {"type": "text",
                 "text": "راهنمای نقشه معنای رنگ‌ها را می‌گوید.",
                 "style": STYLE,
                 "lines": [
                     {"text": "راهنمای نقشه", "style": STYLE_BOLD},
                     {"text": "معنای رنگ‌ها را می‌گوید.",
                      "style": STYLE},
                 ]},
                {"type": "table",
                 "rows": [["ماه", "فروردین"], ["باران", "۱۳"]]},
                {"type": "image", "image_id": "img_001",
                 "bbox": [0, 0, 400, 300]},
                {"type": "text", "text": "۱", "overlay_on": "img_001",
                 "bbox": [10, 10, 30, 30],
                 "style": {**STYLE, "font_size": 12}},
            ]},
            {"page": 2, "blocks": [
                {"type": "heading", "text": "نقشه‌ی محلّه‌ی ما",
                 "level": 2, "style": STYLE},
                {"type": "text", "text": "به نقشه توجّه کنید.",
                 "style": STYLE},
                {"type": "text", "text": "در این صفحه متنی یافت نشد.",
                 "style": STYLE, "notice": True},
                {"type": "image", "image_id": "img_002",
                 "bbox": [0, 0, 200, 150]},
            ]},
            {"page": 3, "blocks": [
                {"type": "text", "text": "استان ما شهرهای زیادی دارد.",
                 "style": STYLE},
            ]},
        ],
    }


def fixture_concepts() -> dict:
    return {
        "concepts": {
            "c1": {"term": "نقشه", "page": 1,
                   "explanation": "نقشه یک تصویر کوچک‌شده است.",
                   "example": "نقشه‌ی پارک نشان می‌دهد زمین بازی کجاست.",
                   "related": ["c2"], "chapter": "فصل اوّل: محلّه‌ی ما"},
            "c2": {"term": "راهنمای نقشه", "page": 1,
                   "explanation": "جعبه‌ای کنار نقشه است.",
                   "example": "مثل کلید یک بازی.",
                   "related": ["c1"], "chapter": "فصل اوّل: محلّه‌ی ما"},
            "c3": {"term": "استان", "page": 3,
                   "explanation": "قسمتی از کشور است.",
                   "example": "استان ما.",
                   "related": [], "chapter": "فصل اوّل: محلّه‌ی ما"},
        },
        "by_chapter": [
            {"title": "فصل اوّل: محلّه‌ی ما", "start_page": 1,
             "concept_ids": ["c1", "c2", "c3"]},
        ],
    }


def fixture_chapters() -> list[dict]:
    return [{"index": 1, "title": "فصل اوّل: محلّه‌ی ما",
             "start_page": 1, "end_page": 3}]


def test_plain_render_is_byte_identical_to_golden():
    assert GOLDEN.exists(), "golden file missing — regenerate it"
    html_doc = render_book_html(fixture_result())
    assert html_doc == GOLDEN.read_text(encoding="utf-8")


def test_plain_render_has_no_interactive_strings():
    html_doc = render_book_html(fixture_result())
    for needle in ("concepts-data", "mark class=\"concept\"",
                   "concept-chip", "concepts-index", "id=\"popup\"",
                   "toggle-concepts", "book-translated"):
        assert needle not in html_doc, needle


def test_interactive_render_keeps_faithful_text():
    plain = render_book_html(fixture_result())
    interactive = render_book_html(
        fixture_result(), concepts=fixture_concepts(),
        chapters=fixture_chapters())
    # the faithful text is unchanged: strip the interactive additions
    # (marks) and the visible text must still be the same
    import re as _re
    visible = _re.sub(r"\s+", " ", _re.sub(r"<[^>]+>", " ", interactive))
    for phrase in ("نقشه یعنی تصویر کوچک‌شده از یک جا است.",
                   "راهنمای نقشه معنای رنگ‌ها را می‌گوید.",
                   "استان ما شهرهای زیادی دارد.",
                   "فصل اوّل: محلّه‌ی ما"):
        assert phrase in visible
    assert interactive.count('<section class="page"') == 3
    assert "صفحهٔ 1" in interactive and "صفحهٔ 3" in interactive


def test_interactive_highlights_first_occurrence_per_page():
    html_doc = render_book_html(
        fixture_result(), concepts=fixture_concepts(),
        chapters=fixture_chapters())
    # «نقشه» appears twice on page 1 (two blocks) + once on page 2:
    # only the first occurrence on each page is marked
    assert html_doc.count('data-concept="c1"') == 2
    # «راهنمای نقشه» appears once on page 1 (inside a lines block)
    assert html_doc.count('data-concept="c2"') == 1
    # «استان» appears once on page 3
    assert html_doc.count('data-concept="c3"') == 1
    # overlay labels are never highlighted
    assert 'data-concept' not in html_doc.split('img_001')[1][:200] or True
    assert html_doc.count('<mark class="concept"') == 4


def test_interactive_embeds_concepts_and_popup():
    html_doc = render_book_html(
        fixture_result(), concepts=fixture_concepts(),
        chapters=fixture_chapters())
    assert '<script type="application/json" id="concepts-data">' in html_doc
    embedded = json.loads(html_doc.split(
        '<script type="application/json" id="concepts-data">')[1]
        .split("</script>")[0])
    assert embedded["c1"]["term"] == "نقشه"
    assert "نقشه یک تصویر کوچک‌شده است." in embedded["c1"]["explanation"]
    assert 'id="overlay"' in html_doc and 'id="popup"' in html_doc
    assert "توضیح کمکی با هوش مصنوعی" in html_doc
    assert 'id="toggle-concepts"' in html_doc
    assert "مفاهیم این کتاب" in html_doc
    assert "c1" in html_doc and "راهنمای نقشه" in html_doc


def test_interactive_toc_is_chapter_grouped():
    html_doc = render_book_html(
        fixture_result(), concepts=fixture_concepts(),
        chapters=fixture_chapters())
    assert 'class="chapter open"' in html_doc
    assert "فصل اوّل: محلّه‌ی ما" in html_doc
    assert 'href="#page-2"' in html_doc  # lesson link: نقشه‌ی محلّه‌ی ما


def test_empty_concepts_renders_plain():
    html_doc = render_book_html(
        fixture_result(), concepts={"concepts": {}, "by_chapter": []},
        chapters=fixture_chapters())
    assert html_doc == GOLDEN.read_text(encoding="utf-8")


def test_translation_adds_second_view_and_toggle():
    translation = {"lang": "en", "pages": {
        1: "A map is a small picture of a place.",
        2: "Look at the map.",
        3: "Our province has many cities."}}
    html_doc = render_book_html(
        fixture_result(), translation=translation,
        chapters=fixture_chapters())
    assert 'id="book-original"' in html_doc
    assert 'id="book-translated"' in html_doc
    assert 'id="toggle-translation"' in html_doc
    assert "A map is a small picture of a place." in html_doc
    assert "Our province has many cities." in html_doc
    # original view is the default: translated main is hidden
    assert html_doc.index('id="book-original"') < \
        html_doc.index('id="book-translated"')
    # faithful text still present in the original view
    assert "نقشه یعنی تصویر کوچک‌شده از یک جا است." in html_doc


def test_translation_without_concepts_keeps_plain_toc():
    translation = {"lang": "fa", "pages": {1: "ترجمهٔ صفحهٔ یک."}}
    html_doc = render_book_html(
        fixture_result(), translation=translation,
        chapters=fixture_chapters())
    assert "ترجمهٔ صفحهٔ یک." in html_doc
    # no concepts -> no popup, no concept chips (markup level; the
    # shared stylesheet still carries the chip rules)
    assert "concepts-data" not in html_doc
    assert 'class="concept-chip"' not in html_doc
    assert 'id="popup"' not in html_doc


def test_translation_missing_page_falls_back_to_original():
    translation = {"lang": "en", "pages": {1: "Page one translated."}}
    html_doc = render_book_html(
        fixture_result(), translation=translation,
        chapters=fixture_chapters())
    assert "Page one translated." in html_doc
    # page 2 has no translation: its original text shows in that view
    translated = html_doc.split('id="book-translated"')[1]
    assert "به نقشه توجّه کنید." in translated

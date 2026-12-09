"""Tests for AI generation: concept validation + translation mapping.

The provider is mocked (a fake complete() returning canned JSON) — no
real model calls here. The live path is covered by the manual end-to-end
check with the real key.
"""

from __future__ import annotations

import json
from unittest.mock import patch

import pytest

from app import ai_generate
from app.ai_generate import (generate_concepts, generate_key_points,
                                parse_json_response, translate_book)


def _result():
    return {"filename": "کتاب آزمون.pdf", "pages": [
        {"page": 1, "blocks": [
            {"type": "heading", "text": "فصل اوّل: محلّه‌ی ما"},
            {"type": "text", "text": "نقشه یعنی تصویر کوچک‌شده از یک جا است."},
            {"type": "text", "text": "راهنمای نقشه معنای رنگ‌ها را می‌گوید."},
        ]},
        {"page": 2, "blocks": [
            {"type": "text", "text": "هر استان چند شهر دارد. مرکز استان مهم است."},
        ]},
    ]}


def _chapters():
    return [{"index": 1, "title": "فصل اوّل: محلّه‌ی ما",
             "start_page": 1, "end_page": 2}]


def test_parse_json_response():
    assert parse_json_response('{"a": 1}') == {"a": 1}
    assert parse_json_response('```json\n{"a": 1}\n```') == {"a": 1}
    assert parse_json_response('```\n[1, 2]\n```') == [1, 2]
    assert parse_json_response("not json") is None
    assert parse_json_response("") is None


def test_generate_concepts_happy_path():
    reply = json.dumps([
        {"term": "نقشه", "explanation": "نقشه یک تصویر کوچک‌شده است.",
         "example": "نقشه‌ی پارک نشان می‌دهد زمین بازی کجاست.",
         "page": 1, "related": ["راهنمای نقشه"]},
        {"term": "راهنمای نقشه", "explanation": "جعبه‌ای کنار نقشه است.",
         "example": "مثل کلید یک بازی.",
         "page": 1, "related": ["نقشه"]},
    ], ensure_ascii=False)
    with patch.object(ai_generate, "complete", return_value=reply):
        out = generate_concepts(object(), _result(), _chapters())
    assert len(out["concepts"]) == 2
    c1, c2 = out["concepts"]["c1"], out["concepts"]["c2"]
    assert c1["term"] == "نقشه" and c1["page"] == 1
    assert c1["related"] == ["c2"]
    assert c2["related"] == ["c1"]
    assert out["by_chapter"][0]["concept_ids"] == ["c1", "c2"]


def test_generate_concepts_drops_invalid():
    reply = json.dumps([
        # term not in the chapter text
        {"term": "اقیانوس", "explanation": "آب زیاد است.",
         "example": "دریا.", "page": 1, "related": []},
        # explanation too long (4 sentences)
        {"term": "نقشه", "explanation": "یک. دو. سه. چهار.",
         "example": "مثال.", "page": 1, "related": []},
        # page outside the chapter
        {"term": "استان", "explanation": "قسمتی از کشور است.",
         "example": "استان ما.", "page": 99, "related": []},
        # duplicate term (second copy dropped)
        {"term": "مرکز استان", "explanation": "شهر مهم استان است.",
         "example": "مثل دفتر مدیر.", "page": 2, "related": []},
        {"term": "مرکز استان", "explanation": "شهر مهم استان است.",
         "example": "مثل دفتر مدیر.", "page": 2, "related": []},
        # empty example
        {"term": "شهر", "explanation": "جایی برای زندگی است.",
         "example": "", "page": 2, "related": []},
    ], ensure_ascii=False)
    with patch.object(ai_generate, "complete", return_value=reply):
        out = generate_concepts(object(), _result(), _chapters())
    assert [c["term"] for c in out["concepts"].values()] == ["مرکز استان"]


def test_generate_concepts_bad_json_means_no_concepts():
    with patch.object(ai_generate, "complete", return_value="oops"):
        out = generate_concepts(object(), _result(), _chapters())
    assert out == {"concepts": {}, "by_chapter": []}


def test_generate_concepts_provider_error_means_no_concepts():
    from app.ai_provider import AIProviderError
    with patch.object(ai_generate, "complete",
                      side_effect=AIProviderError("503")):
        out = generate_concepts(object(), _result(), _chapters())
    assert out == {"concepts": {}, "by_chapter": []}


def test_generate_concepts_no_provider():
    assert generate_concepts(None, _result(), _chapters()) == \
        {"concepts": {}, "by_chapter": []}


def test_generate_concepts_caps_at_twelve():
    items = [{"term": f"مفهوم{i}", "explanation": "توضیح کوتاه.",
              "example": "مثال.", "page": 1, "related": []}
             for i in range(20)]
    # terms must appear in the chapter text: append them to page 1
    result = _result()
    result["pages"][0]["blocks"].append(
        {"type": "text",
         "text": " ".join(f"مفهوم{i}" for i in range(20))})
    reply = json.dumps(items, ensure_ascii=False)
    with patch.object(ai_generate, "complete", return_value=reply):
        out = generate_concepts(object(), result, _chapters())
    assert len(out["concepts"]) == 12


def test_generate_concepts_dedupes_across_chapters():
    reply = json.dumps([
        {"term": "نقشه", "explanation": "توضیح.",
         "example": "مثال.", "page": 1, "related": []},
    ], ensure_ascii=False)
    chapters = [
        {"index": 1, "title": "فصل اول", "start_page": 1, "end_page": 1},
        {"index": 2, "title": "فصل دوم", "start_page": 2, "end_page": 2},
    ]
    with patch.object(ai_generate, "complete", return_value=reply):
        out = generate_concepts(object(), _result(), chapters)
    # «نقشه» is only in chapter 1's text, so chapter 2 keeps nothing
    assert len(out["concepts"]) == 1
    assert len(out["by_chapter"]) == 1


def test_translate_happy_path():
    reply = json.dumps({"pages": [
        {"page": 1, "text": "Map means a small picture of a place."},
        {"page": 2, "text": "Each province has cities."},
    ]})
    with patch.object(ai_generate, "complete", return_value=reply):
        out = translate_book(object(), _result(), _chapters(), "en")
    assert out["lang"] == "en"
    assert out["pages"][1] == "Map means a small picture of a place."
    assert out["pages"][2] == "Each province has cities."


def test_translate_missing_page_falls_back_to_original():
    reply = json.dumps({"pages": [
        {"page": 1, "text": "Translated page one."},
    ]})
    with patch.object(ai_generate, "complete", return_value=reply):
        out = translate_book(object(), _result(), _chapters(), "en")
    assert out["pages"][1] == "Translated page one."
    # page 2 was not in the reply: the original Persian text stays
    assert "مرکز استان" in out["pages"][2]


def test_translate_no_provider_or_bad_lang():
    assert translate_book(None, _result(), _chapters(), "en") == \
        {"lang": "en", "pages": {}}
    assert translate_book(object(), _result(), _chapters(), "xx") == \
        {"lang": "xx", "pages": {}}


def test_translate_provider_error_keeps_pages_empty():
    from app.ai_provider import AIProviderError
    with patch.object(ai_generate, "complete",
                      side_effect=AIProviderError("503")):
        out = translate_book(object(), _result(), _chapters(), "en")
    assert out["pages"] == {}


# ------------------------------------------------------- interactive budget
# (0.16.1: a slow provider must delay the book, never block it —
# no NEW chapter call starts after the deadline passes.)

def _result_5chapters():
    pages = []
    for i in range(1, 6):
        pages.append({"page": i, "blocks": [
            {"type": "heading", "text": f"فصل {i}"},
            {"type": "text", "text": f"متن فصل {i} درباره نقشه و راهنما است."},
        ]})
    return {"filename": "کتاب آزمون.pdf", "pages": pages}


def _chapters_5():
    return [{"index": i, "title": f"فصل {i}",
             "start_page": i, "end_page": i} for i in range(1, 6)]


def _concepts_reply():
    return json.dumps([
        {"term": "نقشه", "explanation": "نقشه یک تصویر کوچک‌شده است.",
         "example": "نقشه‌ی پارک نشان می‌دهد زمین بازی کجاست.",
         "page": 1, "related": ["راهنمای نقشه"]},
        {"term": "راهنمای نقشه", "explanation": "جعبه‌ای کنار نقشه است.",
         "example": "مثل کلید یک بازی.",
         "page": 1, "related": ["نقشه"]},
    ], ensure_ascii=False)


def test_call_ai_passes_timeout():
    from app.ai_generate import _call_ai
    provider = object()
    with patch.object(ai_generate, "complete",
                      return_value="x") as m:
        assert _call_ai(provider, "sys", "usr", timeout=7.0) == "x"
        m.assert_called_once_with(provider, "sys", "usr", timeout=7.0)
    with patch.object(ai_generate, "complete_with_fallback",
                      return_value=("x", "p")) as m:
        assert _call_ai([provider], "sys", "usr", timeout=7.0) == "x"
        m.assert_called_once_with([provider], "sys", "usr", timeout=7.0)


def test_generate_concepts_past_deadline_makes_no_call():
    import time
    from app.ai_generate import _call_ai
    with patch.object(ai_generate, "_call_ai") as m:
        out = generate_concepts(object(), _result_5chapters(),
                                _chapters_5(),
                                deadline=time.monotonic() - 1.0)
    m.assert_not_called()
    assert out == {"concepts": {}, "by_chapter": []}


def test_generate_concepts_stops_after_budget():
    import time
    calls = []

    def slow_call(*args, **kwargs):
        calls.append(1)
        time.sleep(0.3)
        return _concepts_reply()

    with patch.object(ai_generate, "_call_ai", slow_call):
        t0 = time.monotonic()
        out = generate_concepts(object(), _result_5chapters(),
                                _chapters_5(),
                                deadline=t0 + 0.5)
        elapsed = time.monotonic() - t0
    assert 1 <= len(calls) < 5  # stopped early, never ran all chapters
    assert elapsed < 3.0
    assert out["concepts"]  # the chapters done before the budget count


def test_generate_key_points_past_deadline_makes_no_call():
    import time
    from app.ai_generate import generate_key_points
    with patch.object(ai_generate, "_call_ai") as m:
        out = generate_key_points(object(), _result_5chapters(),
                                  _chapters_5(),
                                  deadline=time.monotonic() - 1.0)
    m.assert_not_called()
    assert out == {"chapters": []}

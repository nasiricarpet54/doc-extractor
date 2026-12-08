"""Tests for AI key points: per-chapter bullets + verbatim important
sentences, with server-side grounding validation.

The provider is mocked (a fake complete() returning canned JSON) — no
real model calls here. The live path is covered by the manual end-to-end
check with the real key.
"""

from __future__ import annotations

import json
from unittest.mock import patch

import pytest

from app import ai_generate
from app.ai_generate import generate_key_points
from app.ai_provider import AIProviderError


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


def test_generate_key_points_happy_path():
    reply = json.dumps({
        "key_points": [
            "نقشه یعنی تصویر کوچک‌شده از یک جا است.",
            "راهنمای نقشه معنای رنگ‌ها را می‌گوید.",
            "مرکز استان مهم است.",
        ],
        "important_sentences": [
            "نقشه یعنی تصویر کوچک‌شده از یک جا است.",
            "هر استان چند شهر دارد.",
        ],
    }, ensure_ascii=False)
    with patch.object(ai_generate, "complete", return_value=reply):
        out = generate_key_points(object(), _result(), _chapters())
    assert len(out["chapters"]) == 1
    ch = out["chapters"][0]
    assert ch["chapter"] == "فصل اوّل: محلّه‌ی ما"
    assert ch["start_page"] == 1 and ch["end_page"] == 2
    assert len(ch["points"]) == 3
    assert ch["points"][0].startswith("نقشه یعنی")
    # Important sentences are verbatim, with their page located.
    assert ch["important_sentences"] == [
        {"sentence": "نقشه یعنی تصویر کوچک‌شده از یک جا است.", "page": 1},
        {"sentence": "هر استان چند شهر دارد.", "page": 2},
    ]


def test_generate_key_points_drops_invented_items():
    """A key point whose words are mostly outside the chapter is
    dropped (invented fact); a sentence that is not verbatim in the
    chapter is dropped too."""
    reply = json.dumps({
        "key_points": [
            "نقشه یعنی تصویر کوچک‌شده از یک جا است.",
            "پایتخت ایران تهران است و جمعیت آن بسیار زیاد است.",
        ],
        "important_sentences": [
            "نقشه یعنی تصویر کوچک‌شده از یک جا است.",
            "تهران پایتخت ایران است.",
        ],
    }, ensure_ascii=False)
    with patch.object(ai_generate, "complete", return_value=reply):
        out = generate_key_points(object(), _result(), _chapters())
    ch = out["chapters"][0]
    assert ch["points"] == ["نقشه یعنی تصویر کوچک‌شده از یک جا است."]
    assert ch["important_sentences"] == [
        {"sentence": "نقشه یعنی تصویر کوچک‌شده از یک جا است.", "page": 1}]


def test_generate_key_points_caps_and_dedupes():
    """At most 8 points and 5 sentences per chapter; duplicates go."""
    points = [
        "نقشه یعنی تصویر کوچک‌شده از یک جا است.",
        "راهنمای نقشه معنای رنگ‌ها را می‌گوید.",
        "هر استان چند شهر دارد.",
        "مرکز استان مهم است.",
        "نقشه یعنی تصویر کوچک‌شده از یک جا است.",  # duplicate
        "نقشه یعنی تصویر کوچک‌شده از یک جا است.",
        "راهنمای نقشه معنای رنگ‌ها را می‌گوید.",
        "هر استان چند شهر دارد.",
        "مرکز استان مهم است.",
        "نقشه یعنی تصویر کوچک‌شده از یک جا است.",
    ]
    sentences = [
        "نقشه یعنی تصویر کوچک‌شده از یک جا است.",
        "راهنمای نقشه معنای رنگ‌ها را می‌گوید.",
        "هر استان چند شهر دارد.",
        "مرکز استان مهم است.",
        "نقشه یعنی تصویر کوچک‌شده از یک جا است.",  # duplicate
        "راهنمای نقشه معنای رنگ‌ها را می‌گوید.",
    ]
    reply = json.dumps({"key_points": points,
                        "important_sentences": sentences},
                       ensure_ascii=False)
    with patch.object(ai_generate, "complete", return_value=reply):
        out = generate_key_points(object(), _result(), _chapters())
    ch = out["chapters"][0]
    assert len(ch["points"]) == 4  # 4 distinct grounded points
    assert len(ch["important_sentences"]) == 4  # 4 distinct verbatim ones


def test_generate_key_points_no_provider():
    assert generate_key_points(None, _result(), _chapters()) == {"chapters": []}
    assert generate_key_points(object(), _result(), []) == {"chapters": []}


def test_generate_key_points_bad_reply():
    with patch.object(ai_generate, "complete", return_value="oops"):
        out = generate_key_points(object(), _result(), _chapters())
    assert out == {"chapters": []}


def test_generate_key_points_provider_error_skips_chapter():
    """One failing chapter does not stop the next chapter."""
    chapters = [
        {"index": 1, "title": "فصل اوّل", "start_page": 1, "end_page": 1},
        {"index": 2, "title": "فصل دوم", "start_page": 2, "end_page": 2},
    ]
    calls = {"n": 0}

    def flaky(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise AIProviderError("down")
        return json.dumps({
            "key_points": ["مرکز استان مهم است."],
            "important_sentences": ["مرکز استان مهم است."],
        }, ensure_ascii=False)

    with patch.object(ai_generate, "complete", side_effect=flaky):
        out = generate_key_points(object(), _result(), chapters)
    assert len(out["chapters"]) == 1
    assert out["chapters"][0]["chapter"] == "فصل دوم"
    assert out["chapters"][0]["points"] == ["مرکز استان مهم است."]


def test_generate_key_points_long_point_dropped():
    """A point longer than 2 short sentences (or > 400 chars) is dropped."""
    reply = json.dumps({
        "key_points": ["نقشه یعنی تصویر کوچک‌شده از یک جا است. " * 30],
        "important_sentences": [],
    }, ensure_ascii=False)
    with patch.object(ai_generate, "complete", return_value=reply):
        out = generate_key_points(object(), _result(), _chapters())
    assert out == {"chapters": []}

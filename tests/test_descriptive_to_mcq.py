"""Tests for descriptive questions -> four-choice questions (0.17.1).

Covers the deterministic parser (parse_descriptive_text), the AI
conversion (descriptive_to_mcq, stubbed provider — no network), the
POST /api/descriptive-to-mcq endpoint, and the extract-mode payload
shape from build_exam_questions. No AI call is ever made for real:
every conversion test stubs complete_with_fallback.
"""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from app.ai_provider import AIProviderError
from app.exam_questions import (
    ExamQuestionsError,
    build_exam_questions,
    descriptive_to_mcq,
    parse_descriptive_text,
)

GOOD_MCQ = json.dumps({
    "answerable": True,
    "question_text": "فتوسنتز چیست؟",
    "options": ["فرایند ساخت غذا در گیاه", "تنفس گیاه",
                "تبخیر آب از برگ", "جذب آب از ریشه"],
    "correct_option": "A",
    "explanation": "در فتوسنتز گیاه با نور خورشید غذا می‌سازد.",
}, ensure_ascii=False)


def _result_from_text(text: str) -> dict:
    pages = []
    for i, p in enumerate(text.split("\f"), start=1):
        blocks = [{"type": "text", "text": ln}
                  for ln in p.split("\n") if ln.strip()]
        pages.append({"page": i, "blocks": blocks})
    return {"filename": "questions.txt", "pages": pages, "images": []}


# ---------------------------------------------------------------- parser

def test_numbered_descriptive_without_options():
    text = ("1. عوامل موثر بر رشد گیاه را نام ببرید.\n"
            "2. فتوسنتز چیست؟\n")
    rows = parse_descriptive_text(_result_from_text(text))
    assert len(rows) == 2
    assert rows[0]["number"] == 1
    assert "عوامل موثر بر رشد گیاه" in rows[0]["question_text"]
    assert rows[1]["number"] == 2
    assert rows[1]["question_text"] == "فتوسنتز چیست؟"
    assert rows[0]["chapter"] is None
    assert rows[0]["difficulty"] is None
    assert rows[0]["source_page"] == 1


def test_numbered_with_two_options_is_descriptive_with_options_kept():
    text = ("1. کدام یک عنصر است؟\n"
            "الف) اکسیژن\nب) آب\n"
            "2. فتوسنتز چیست؟\n")
    rows = parse_descriptive_text(_result_from_text(text))
    assert len(rows) == 2
    first = rows[0]
    assert first["number"] == 1
    # The partial options stay in the staged text: the reviewer must
    # see the whole original question.
    assert "اکسیژن" in first["question_text"]
    assert "آب" in first["question_text"]
    assert rows[1]["number"] == 2


def test_numbered_with_four_options_is_an_mcq_not_descriptive():
    text = ("-1 کدام یک عنصر است؟\n"
            "الف - اکسیژن\nب - آب\nج - نمک\nد - شکر\n")
    rows = parse_descriptive_text(_result_from_text(text))
    assert rows == []


def test_unnumbered_question_mark_is_descriptive():
    text = "فتوسنتز چیست؟\nدر گیاهان چگونه انجام می‌شود؟\n"
    rows = parse_descriptive_text(_result_from_text(text))
    assert len(rows) == 2
    assert rows[0]["number"] is None
    assert rows[0]["question_text"] == "فتوسنتز چیست؟"
    assert rows[1]["question_text"] == "در گیاهان چگونه انجام می‌شود؟"


def test_task_word_opens_a_descriptive_question():
    text = ("توضیح دهید: فتوسنتز چگونه انجام می‌شود.\n"
            "مراحل رشد گیاه را نام ببرید.\n")
    rows = parse_descriptive_text(_result_from_text(text))
    assert len(rows) == 2
    assert "فتوسنتز چگونه انجام می‌شود" in rows[0]["question_text"]


def test_key_section_lines_are_never_questions():
    text = ("1. فتوسنتز چیست؟\n"
            "پاسخنامه\n"
            "1-ب 2-الف\n"
            "ب\n"
            "2. عوامل موثر بر رشد گیاه را نام ببرید.\n")
    rows = parse_descriptive_text(_result_from_text(text))
    texts = [r["question_text"] for r in rows]
    assert len(rows) == 2
    assert not any("پاسخنامه" in t for t in texts)
    assert not any(t.strip() in ("ب", "الف") for t in texts)


def test_bare_option_run_inside_a_section_is_an_mcq():
    text = ("سوالات شایستگی 1 فیزیولوژی\n"
            "فتوسنتز چیست؟\n"
            "نور خورشید\n"
            "آب کافی\n"
            "خاک مناسب\n"
            "دمای مناسب\n")
    rows = parse_descriptive_text(_result_from_text(text))
    assert rows == []


def test_bare_option_run_outside_a_section_is_descriptive():
    text = ("فتوسنتز چیست؟\n"
            "نور خورشید\n"
            "آب کافی\n"
            "خاک مناسب\n"
            "دمای مناسب\n")
    rows = parse_descriptive_text(_result_from_text(text))
    assert len(rows) == 1
    assert "فتوسنتز چیست؟" in rows[0]["question_text"]


def test_chapter_and_difficulty_come_from_headings():
    text = ("سوالات شایستگی 2 فیزیولوژی گیاه\n"
            "سوالات آسان\n"
            "1. فتوسنتز چیست؟\n"
            "سوالات سخت\n"
            "2. مراحل فتوسنتز را شرح دهید.\n")
    rows = parse_descriptive_text(_result_from_text(text))
    assert len(rows) == 2
    assert rows[0]["chapter"] == "فیزیولوژی گیاه"
    assert rows[0]["difficulty"] == "easy"
    assert rows[1]["difficulty"] == "hard"


def test_continuation_lines_join_the_stem():
    text = ("1. عوامل موثر بر رشد گیاه\n"
            "را نام ببرید.\n")
    rows = parse_descriptive_text(_result_from_text(text))
    assert len(rows) == 1
    assert rows[0]["question_text"] == "عوامل موثر بر رشد گیاه را نام ببرید."


def test_a_year_is_not_a_question_number():
    text = "1403. نتایج آزمون اعلام شد\n"
    rows = parse_descriptive_text(_result_from_text(text))
    assert rows == []


def test_duplicates_are_staged_once():
    text = ("1. فتوسنتز چیست؟\n"
            "2. فتوسنتز چیست؟\n")
    rows = parse_descriptive_text(_result_from_text(text))
    assert len(rows) == 1


def test_build_extract_returns_descriptive_and_counts():
    text = ("-1 کدام یک عنصر است؟\n"
            "الف - اکسیژن\nب - آب\nج - نمک\nد - شکر\n"
            "پاسخنامه\n1-الف\n"
            "2. فتوسنتز چیست؟\n")
    spec = {"mode": "extract", "grade": "دهم", "subject": "زیست‌شناسی",
            "chapter": "عمومی", "count": 8, "key": {}}
    payload = build_exam_questions(_result_from_text(text), spec, None)
    assert len(payload["questions"]) == 1
    assert payload["questions"][0]["correct_option"] == "A"
    assert len(payload["descriptive"]) == 1
    assert payload["descriptive"][0]["question_text"] == "فتوسنتز چیست؟"
    assert payload["counts"]["descriptive"] == 1
    assert payload["counts"]["accepted"] == 1


# ---------------------------------------------------------------- conversion

def test_convert_valid_mcq(monkeypatch):
    import app.exam_questions as eq

    monkeypatch.setattr(eq, "complete_with_fallback",
                        lambda *a, **k: (GOOD_MCQ, "gemini:test"))
    q = descriptive_to_mcq([object()], "فتوسنتز چیست؟",
                           {"subject": "زیست‌شناسی"})
    assert q["question_text"] == "فتوسنتز چیست؟"
    assert q["option_a"] == "فرایند ساخت غذا در گیاه"
    assert q["correct_option"] == "A"
    assert "فتوسنتز" in q["explanation"]


def test_convert_answerable_false_is_an_error_not_a_guess(monkeypatch):
    import app.exam_questions as eq

    body = json.dumps({"answerable": False,
                       "reason": "در متن هیچ اطلاعاتی نیست."},
                      ensure_ascii=False)
    monkeypatch.setattr(eq, "complete_with_fallback",
                        lambda *a, **k: (body, "gemini:test"))
    with pytest.raises(ExamQuestionsError) as exc:
        descriptive_to_mcq([object()], "سوال مبهم؟", {})
    assert "جواب قطعی" in str(exc.value)


def test_convert_invalid_json_is_an_error(monkeypatch):
    import app.exam_questions as eq

    monkeypatch.setattr(eq, "complete_with_fallback",
                        lambda *a, **k: ("نه JSON", "gemini:test"))
    with pytest.raises(ExamQuestionsError) as exc:
        descriptive_to_mcq([object()], "فتوسنتز چیست؟", {})
    assert "معتبر نیست" in str(exc.value)


def test_convert_duplicate_options_is_an_error(monkeypatch):
    import app.exam_questions as eq

    body = json.dumps({
        "answerable": True, "question_text": "فتوسنتز چیست؟",
        "options": ["الف", "الف", "ب", "ج"],
        "correct_option": "A", "explanation": "توضیح."},
        ensure_ascii=False)
    monkeypatch.setattr(eq, "complete_with_fallback",
                        lambda *a, **k: (body, "gemini:test"))
    with pytest.raises(ExamQuestionsError):
        descriptive_to_mcq([object()], "فتوسنتز چیست؟", {})


def test_convert_no_provider_is_an_error():
    with pytest.raises(ExamQuestionsError) as exc:
        descriptive_to_mcq(None, "فتوسنتز چیست؟", {})
    assert "پیکربندی نشده" in str(exc.value)
    with pytest.raises(ExamQuestionsError):
        descriptive_to_mcq([], "فتوسنتز چیست؟", {})


def test_convert_all_providers_fail_is_an_error(monkeypatch):
    import app.exam_questions as eq

    def _fail(*a, **k):
        err = AIProviderError("سهمیهٔ همهٔ ارائه‌دهنده‌ها تمام شد: x")
        err.all_failed = True
        raise err

    monkeypatch.setattr(eq, "complete_with_fallback", _fail)
    with pytest.raises(ExamQuestionsError) as exc:
        descriptive_to_mcq([object()], "فتوسنتز چیست؟", {})
    assert "سهمیه" in str(exc.value)


# ---------------------------------------------------------------- endpoint

def _providers_json() -> str:
    return json.dumps([{"id": "ai-1", "type": "gemini",
                        "api_key": "sk-test-xxxx",
                        "base_url": "",
                        "model": "gemini-3-flash-preview"}])


def test_endpoint_success(monkeypatch):
    import app.exam_questions as eq
    from app.main import app

    monkeypatch.setattr(eq, "complete_with_fallback",
                        lambda *a, **k: (GOOD_MCQ, "gemini:test"))
    with TestClient(app) as client:
        r = client.post("/api/descriptive-to-mcq",
                        data={"text": "فتوسنتز چیست؟",
                              "grade": "دهم", "subject": "زیست‌شناسی",
                              "ai_providers": _providers_json()})
        assert r.status_code == 200
        body = r.json()
        assert body["ok"] is True
        assert body["question"]["correct_option"] == "A"
        assert "sk-test-xxxx" not in r.text


def test_endpoint_answerable_false(monkeypatch):
    import app.exam_questions as eq
    from app.main import app

    body = json.dumps({"answerable": False, "reason": "مبهم است."},
                      ensure_ascii=False)
    monkeypatch.setattr(eq, "complete_with_fallback",
                        lambda *a, **k: (body, "gemini:test"))
    with TestClient(app) as client:
        r = client.post("/api/descriptive-to-mcq",
                        data={"text": "سوال مبهم؟",
                              "ai_providers": _providers_json()})
        assert r.status_code == 200
        assert r.json()["ok"] is False
        assert "جواب قطعی" in r.json()["error"]


def test_endpoint_no_provider(monkeypatch):
    from app.main import app

    for var in ("GEMINI_API_KEY", "OPENAI_API_KEY", "DEEPSEEK_API_KEY",
                "OPENROUTER_API_KEY"):
        monkeypatch.delenv(var, raising=False)
    with TestClient(app) as client:
        r = client.post("/api/descriptive-to-mcq",
                        data={"text": "فتوسنتز چیست؟"})
        assert r.status_code == 200
        assert r.json()["ok"] is False
        assert "پیکربندی نشده" in r.json()["error"]


def test_endpoint_empty_text():
    from app.main import app

    with TestClient(app) as client:
        r = client.post("/api/descriptive-to-mcq", data={"text": "   "})
        assert r.status_code == 200
        assert r.json()["ok"] is False

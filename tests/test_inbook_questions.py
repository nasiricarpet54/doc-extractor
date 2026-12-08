"""In-book question detection (Mini App Phase 2.1): the sample book
yields 0 (no false positives); a synthetic book with exercises +
four-choice items + a per-chapter key yields its questions with the
right answers, chapters and provenance; open questions need AI and are
rejected without it."""

from __future__ import annotations

import json

import pytest

from app.concepts import split_chapters
from app.inbook_questions import detect_inbook_questions


def _b(kind, text, **kw):
    block = {"type": kind, "text": text, "page": 1}
    block.update(kw)
    return block


def _result(pages):
    return {"filename": "book.docx",
            "pages": [{"page": n, "blocks": bs} for n, bs in pages]}


def _sample_like():
    """The Mini App sample book shape: title + 2 chapters, prose only,
    no exercises, no numbered questions, no key."""
    return _result([
        (1, [_b("heading", "کتاب نمونه: مراقبت پوست و ناخن", level=1),
             _b("heading", "فصل ۱: بهداشت فردی", level=1),
             _b("text", "بهداشت فردی یعنی رعایت نظافت بدن، شست‌وشوی منظم دست‌ها."),
             _b("text", "بیماری ایدز به سیستم دفاعی بدن حمله می‌کند.")]),
        (2, [_b("heading", "فصل ۲: پوست", level=1),
             _b("text", "پوست از سه لایه تشکیل شده است: اپیدرم، درم و هیپودرم."),
             _b("text", "PH معیاری است برای اندازه‌گیری خاصیت اسیدی و قلیایی مواد.")]),
    ])


def _synthetic():
    """2 chapters; each ends with a تمرین section (one four-choice item
    + one open question); a پاسخنامه at the end names the chapter for
    each key line (numbers restart per chapter)."""
    return _result([
        (1, [_b("heading", "کتاب نمونه", level=1),
             _b("heading", "فصل ۱: بهداشت فردی", level=1),
             _b("text", "بهداشت فردی یعنی رعایت نظافت بدن و شست‌وشوی منظم دست‌ها."),
             _b("heading", "تمرین", level=2),
             _b("text", "۱. بهداشت فردی یعنی چه؟\nالف - رعایت نظافت بدن\nب - خواب زیاد\nج - غذای چرب\nد - ورزش نکردن\nتوضیح: بهداشت فردی همان رعایت نظافت بدن است."),
             _b("text", "۲. چرا باید دست‌ها را شست؟")]),
        (2, [_b("heading", "فصل ۲: پوست", level=1),
             _b("text", "پوست از سه لایه تشکیل شده است: اپیدرم، درم و هیپودرم."),
             _b("heading", "تمرین", level=2),
             _b("text", "۱. پوست از چند لایه تشکیل شده است؟\nالف - دو لایه\nب - سه لایه\nج - چهار لایه\nd - پنج لایه\nتوضیح: پوست سه لایه دارد: اپیدرم، درم و هیپودرم."),
             _b("text", "۲. لایهٔ بیرونی پوست چه نام دارد؟"),
             _b("heading", "پاسخنامه", level=1),
             _b("text", "فصل ۱: ۱-الف ۲-ب"),
             _b("text", "فصل ۲: ۱-ب ۲-الف")]),
    ])


def test_sample_book_finds_zero():
    payload = detect_inbook_questions(_sample_like(), "—", "ناخن", None)
    assert payload["mode"] == "inbook"
    assert payload["questions"] == []
    assert payload["counts"]["accepted"] == 0
    # no false positives, and nothing rejected either: there is simply
    # nothing question-shaped in the book
    assert payload["counts"]["rejected"] == 0


def test_synthetic_four_choice_from_book_key():
    # No AI: the keyed four-choice items must still come through; the
    # two open questions are rejected (they need AI to build choices).
    payload = detect_inbook_questions(_synthetic(), "—", "ناخن", None)
    qs = payload["questions"]
    assert payload["counts"]["accepted"] == 2
    assert {q["question_text"] for q in qs} == {
        "بهداشت فردی یعنی چه؟",
        "پوست از چند لایه تشکیل شده است؟",
    }
    by_chapter = {q["chapter"]: q for q in qs}
    # numbers restart per chapter — chapter 1's Q1 is A, chapter 2's Q1 is B
    assert by_chapter["فصل ۱: بهداشت فردی"]["correct_option"] == "A"
    assert by_chapter["فصل ۲: پوست"]["correct_option"] == "B"
    assert all(q["answer_source"] == "from-book-key" for q in qs)
    assert all(q["options_source"] == "printed" for q in qs)
    assert all(q["explanation"] for q in qs)
    assert by_chapter["فصل ۱: بهداشت فردی"]["source_page"] == 1
    assert by_chapter["فصل ۲: پوست"]["source_page"] == 2
    # the open questions were rejected, not invented
    assert payload["counts"]["rejected"] == 2
    assert all("open question" in r["error"] for r in payload["rejected"])


def test_synthetic_open_questions_built_with_ai(monkeypatch):
    import app.inbook_questions as ib

    def fake_complete(provider, system, user, temperature=0.2, timeout=120.0):
        if "چهارگزینه‌ای بساز" in user:
            if "دست‌ها را شست" in user:
                return json.dumps({"options": [
                    "برای پاکیزگی و پیشگیری از بیماری",
                    "برای زیبایی ناخن", "برای خواب بهتر",
                    "برای تقویت مو"],
                    "correct_option": "A",
                    "explanation": "شست‌وشوی دست‌ها از بیماری پیشگیری می‌کند."},
                    ensure_ascii=False)
            return json.dumps({"options": [
                "اپیدرم", "درم", "هیپودرم", "چربی"],
                "correct_option": "A",
                "explanation": "لایهٔ بیرونی پوست اپیدرم است."},
                ensure_ascii=False)
        raise AssertionError("unexpected AI call: " + user[:80])

    monkeypatch.setattr(ib, "complete", fake_complete)
    payload = detect_inbook_questions(_synthetic(), "—", "ناخن",
                                      provider=object())
    qs = payload["questions"]
    assert payload["counts"]["accepted"] == 4
    open_qs = [q for q in qs if q["options_source"] == "generated"]
    assert len(open_qs) == 2
    assert all(q["answer_source"] == "derived" for q in open_qs)
    assert all(q["explanation"] for q in open_qs)
    assert payload["counts"]["rejected"] == 0


def test_four_choice_without_key_needs_ai(monkeypatch):
    """A printed four-choice item with no key anywhere: without AI it
    is rejected (no answer), with AI it is derived from the book text."""
    result = _result([
        (1, [_b("heading", "فصل ۱: بهداشت فردی", level=1),
             _b("text", "بهداشت فردی یعنی رعایت نظافت بدن."),
             _b("heading", "تمرین", level=2),
             _b("text", "۱. بهداشت فردی یعنی چه؟\nالف - رعایت نظافت بدن\nب - خواب زیاد\nج - غذای چرب\nد - ورزش نکردن")]),
    ])
    payload = detect_inbook_questions(result, "—", "ناخن", None)
    assert payload["questions"] == []
    assert payload["counts"]["rejected"] == 1

    import app.inbook_questions as ib

    def fake_complete(provider, system, user, temperature=0.2, timeout=120.0):
        return json.dumps({"correct_option": "A",
                           "explanation": "متن فصل می‌گوید بهداشت فردی رعایت نظافت بدن است."},
                          ensure_ascii=False)

    monkeypatch.setattr(ib, "complete", fake_complete)
    # the row has no explanation in the book either — the same AI call
    # supplies it, so the question is accepted as derived
    payload = detect_inbook_questions(result, "—", "ناخن", provider=object())
    assert payload["counts"]["accepted"] == 1
    q = payload["questions"][0]
    assert q["correct_option"] == "A"
    assert q["answer_source"] == "derived"
    assert q["options_source"] == "printed"


def test_split_chapters_printed_page_from_toc():
    """TOC path: printed pages come from the book's own contents list."""
    result = _result([
        (1, [_b("heading", "فهرست", level=1),
             _b("heading", "فصل ۱", level=1),
             _b("text", "درس اول: بهداشت فردی ..... ۵"),
             _b("heading", "فصل ۲", level=1),
             _b("text", "درس دوم: مراقبت پوست ..... ۹")]),
        (2, [_b("heading", "درس اول: بهداشت فردی", level=1),
             _b("text", "متن درس اول")]),
        (3, [_b("heading", "درس دوم: مراقبت پوست", level=1),
             _b("text", "متن درس دوم")]),
    ])
    chapters = split_chapters(result)
    assert len(chapters) == 2
    assert chapters[0]["start_page"] == 2
    assert chapters[1]["start_page"] == 3
    # printed pages are the TOC digits (offset 2-5 = -3)
    assert chapters[0]["printed_page"] == 5
    assert chapters[1]["printed_page"] == 9

"""Tests for POST /api/proofread-questions, POST /api/answer-questions
and the Excel keyless-row rejection payload.

No real AI calls: complete_any is monkeypatched in app.exam_questions.
The Excel part runs parse_excel_questions directly on an in-memory
workbook — also no AI.
"""

from __future__ import annotations

import io
import json

import openpyxl

import app.exam_questions as eq
import app.main as main_mod
from app.ai_provider import AIProviderError
from app.exam_questions import _answer_batch, _proofread_batch
from app.excel_questions import parse_excel_questions
from app.main import app
from fastapi.testclient import TestClient

PROVIDERS = json.dumps([{"id": "fake", "type": "custom",
                         "api_key": "sk-test",
                         "base_url": "http://127.0.0.1:9",
                         "model": "m"}])

FA_HEADERS = ["سوال", "گزینه الف", "گزینه ب", "گزینه ج", "گزینه د",
              "پاسخ صحیح", "توضیح تشریحی", "فصل", "سختی", "پایه", "درس"]


def _q(n, stem=None):
    return {"number": n,
            "question_text": stem or f"سؤال {n}؟",
            "options": ["یک", "دو", "سه", "چهار"]}


def _xlsx_bytes(headers, rows):
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(headers)
    for row in rows:
        ws.append(row)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


# ---------------------------------------------------------------- proofread


def test_proofread_suggestions_shape(monkeypatch):
    """Suggestions carry exactly {field, original, suggested, reason};
    field names are stem/option_a..d; proofread counts questions with
    at least one suggestion."""

    def fake_complete_any(provider_or_list, system, user):
        return json.dumps({
            "1": [{"field": "stem", "original": "سوال غلط",
                   "suggested": "سؤال درست", "reason": "املا"},
                  {"field": "option_b", "original": "دوو",
                   "suggested": "دو", "reason": "تایپی"}],
            "2": [],
        }, ensure_ascii=False)

    monkeypatch.setattr(eq, "complete_any", fake_complete_any)
    rows = main_mod._validate_mcq_rows([_q(1), _q(2)])
    out = _proofread_batch("fake-provider", rows)
    assert set(out) == {1}
    assert len(out[1]) == 2
    assert out[1][0] == {"field": "stem", "original": "سوال غلط",
                         "suggested": "سؤال درست", "reason": "املا"}
    assert out[1][1]["field"] == "option_b"
    assert set(out[1][0]) == {"field", "original", "suggested", "reason"}

    with TestClient(app) as client:
        r = client.post("/api/proofread-questions",
                        data={"questions": json.dumps([_q(1), _q(2)],
                                                      ensure_ascii=False),
                              "ai_providers": PROVIDERS})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True, body
    assert body["proofread"] == 1
    assert body["requested"] == 2
    assert body["suggestions"]["1"][0]["field"] == "stem"


def test_proofread_digits_returned_verbatim(monkeypatch):
    """A suggestion whose original/suggested text contains digits is
    returned exactly as the model wrote it — no digit normalization."""

    def fake_complete_any(provider_or_list, system, user):
        return json.dumps({
            "1": [{"field": "stem",
                   "original": "در سال 1402 چه شد؟",
                   "suggested": "در سال 1403 چه شد؟",
                   "reason": "عدد"}],
        }, ensure_ascii=False)

    monkeypatch.setattr(eq, "complete_any", fake_complete_any)
    out = _proofread_batch("fake-provider",
                           main_mod._validate_mcq_rows([_q(1)]))
    assert out[1][0]["original"] == "در سال 1402 چه شد؟"
    assert out[1][0]["suggested"] == "در سال 1403 چه شد؟"


def test_proofread_malformed_batch_skipped_not_fatal(monkeypatch):
    """11 questions = 2 batches of 10 + 1. A malformed AI reply for
    the first batch yields no suggestions for those 10, but the
    second batch still returns its suggestion."""

    def fake_complete_any(provider_or_list, system, user):
        if '"number": 11' in user:
            return json.dumps({"11": [{"field": "stem", "original": "الف",
                                       "suggested": "ب", "reason": "x"}]},
                              ensure_ascii=False)
        return "this is not json at all {{{"

    monkeypatch.setattr(eq, "complete_any", fake_complete_any)
    rows = [_q(i + 1) for i in range(11)]
    with TestClient(app) as client:
        r = client.post("/api/proofread-questions",
                        data={"questions": json.dumps(rows, ensure_ascii=False),
                              "ai_providers": PROVIDERS})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True, body
    assert body["proofread"] == 1
    assert body["requested"] == 11
    assert set(body["suggestions"]) == {"11"}


def test_proofread_no_provider(monkeypatch):
    """No provider configured at all: ok:false with a Persian error."""

    def no_provider(*a, **k):
        raise AIProviderError("no provider")

    monkeypatch.setattr(main_mod, "resolve_provider", no_provider)
    with TestClient(app) as client:
        r = client.post("/api/proofread-questions",
                        data={"questions": json.dumps([_q(1)],
                                                      ensure_ascii=False)})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is False
    assert "ارائه‌دهنده" in body["error"]


def test_proofread_more_than_50_refused(monkeypatch):
    """More than 50 questions: refused, never partially run."""
    calls = []
    monkeypatch.setattr(eq, "complete_any",
                        lambda *a, **k: calls.append(1) or "{}")
    many = [_q(i + 1) for i in range(51)]
    with TestClient(app) as client:
        r = client.post("/api/proofread-questions",
                        data={"questions": json.dumps(many, ensure_ascii=False),
                              "ai_providers": PROVIDERS})
    assert r.json()["ok"] is False
    assert calls == []


def test_proofread_invalid_items_skipped(monkeypatch):
    """Empty stem, 3 options, duplicate options and a non-dict item
    are skipped; the one valid row is still proofread."""
    monkeypatch.setattr(
        eq, "complete_any",
        lambda *a, **k: json.dumps(
            {"5": [{"field": "stem", "original": "الف",
                    "suggested": "ب", "reason": "x"}]}, ensure_ascii=False))
    rows = [
        {"number": 1, "question_text": "  ",
         "options": ["یک", "دو", "سه", "چهار"]},          # empty stem
        {"number": 2, "question_text": "سؤال؟",
         "options": ["یک", "دو", "سه"]},                    # 3 options
        {"number": 3, "question_text": "سؤال؟",
         "options": ["یک", "یک", "سه", "چهار"]},            # duplicates
        "not a dict",
        _q(5),
    ]
    with TestClient(app) as client:
        r = client.post("/api/proofread-questions",
                        data={"questions": json.dumps(rows, ensure_ascii=False),
                              "ai_providers": PROVIDERS})
    body = r.json()
    assert body["ok"] is True, body
    assert body["requested"] == 1
    assert body["proofread"] == 1
    assert set(body["suggestions"]) == {"5"}


# ------------------------------------------------------------------- answer


def test_answer_letters_and_null(monkeypatch):
    """The answer endpoint returns the model's letter, and null for a
    question the model judged undeterminable — never an invented
    letter."""

    def fake_complete_any(provider_or_list, system, user):
        return json.dumps({"1": "B", "2": None, "3": "d"},
                          ensure_ascii=False)

    monkeypatch.setattr(eq, "complete_any", fake_complete_any)
    out = _answer_batch("fake-provider",
                        main_mod._validate_mcq_rows([_q(1), _q(2), _q(3)]))
    assert out == {1: "B", 2: None, 3: "D"}  # lowercase "d" normalized

    rows = [_q(1), _q(2), _q(3)]
    with TestClient(app) as client:
        r = client.post("/api/answer-questions",
                        data={"questions": json.dumps(rows, ensure_ascii=False),
                              "ai_providers": PROVIDERS})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True, body
    assert body["answers"] == {"1": "B", "2": None, "3": "D"}
    assert body["answered"] == 2  # letters only; the null is not counted
    assert body["requested"] == 3


def test_answer_all_providers_fail(monkeypatch):
    """Every provider failing fails the whole call with a Persian
    error (ok:false), never a fabricated letter."""

    def failing(provider_or_list, system, user):
        err = AIProviderError("همهٔ ارائه‌دهنده‌های هوش مصنوعی ناموفق بودند")
        err.all_failed = True
        raise err

    monkeypatch.setattr(eq, "complete_any", failing)
    with TestClient(app) as client:
        r = client.post("/api/answer-questions",
                        data={"questions": json.dumps([_q(1)],
                                                      ensure_ascii=False),
                              "ai_providers": PROVIDERS})
    body = r.json()
    assert body["ok"] is False
    assert "هوش مصنوعی" in body["error"]


def test_answer_no_provider_and_too_many(monkeypatch):
    def no_provider(*a, **k):
        raise AIProviderError("no provider")

    monkeypatch.setattr(main_mod, "resolve_provider", no_provider)
    with TestClient(app) as client:
        r = client.post("/api/answer-questions",
                        data={"questions": json.dumps([_q(1)],
                                                      ensure_ascii=False)})
        assert r.json()["ok"] is False
        assert "ارائه‌دهنده" in r.json()["error"]
        many = [_q(i + 1) for i in range(51)]
        r2 = client.post("/api/answer-questions",
                         data={"questions": json.dumps(many, ensure_ascii=False),
                               "ai_providers": PROVIDERS})
        assert r2.json()["ok"] is False


def test_answer_malformed_batch_skipped(monkeypatch):
    """A malformed AI reply for one batch contributes no answers for
    that batch; the other batch still answers."""

    def fake_complete_any(provider_or_list, system, user):
        if '"number": 11' in user:
            return json.dumps({"11": "C"}, ensure_ascii=False)
        return "[not json"

    monkeypatch.setattr(eq, "complete_any", fake_complete_any)
    rows = [_q(i + 1) for i in range(11)]
    with TestClient(app) as client:
        r = client.post("/api/answer-questions",
                        data={"questions": json.dumps(rows, ensure_ascii=False),
                              "ai_providers": PROVIDERS})
    body = r.json()
    assert body["ok"] is True, body
    assert body["answers"] == {"11": "C"}
    assert body["answered"] == 1
    assert body["requested"] == 11


def test_answer_invalid_items_skipped(monkeypatch):
    monkeypatch.setattr(eq, "complete_any",
                        lambda *a, **k: json.dumps({"7": "A"},
                                                    ensure_ascii=False))
    rows = [
        {"number": 1, "question_text": "",  # empty stem
         "options": ["یک", "دو", "سه", "چهار"]},
        {"number": 2, "question_text": "سؤال؟",
         "options": ["یک", "دو", "سه", "چهار", "پنج"]},  # 5 options
        _q(7),
    ]
    with TestClient(app) as client:
        r = client.post("/api/answer-questions",
                        data={"questions": json.dumps(rows, ensure_ascii=False),
                              "ai_providers": PROVIDERS})
    body = r.json()
    assert body["ok"] is True, body
    assert body["requested"] == 1
    assert body["answers"] == {"7": "A"}


# ------------------------------------------------- Excel keyless rejection


def test_excel_keyless_row_carries_parsed_data():
    """An Excel row without a correct answer is rejected AND carries
    its parsed question_text + 4 options (plus chapter, source_page,
    difficulty, explanation) so the Mini App can AI-answer it."""
    rows = [
        ["سؤال بدون جواب", "الف۱", "ب۱", "ج۱", "د۱", "",
         "توضیح دارد.", "فصل ۱", "متوسط", "دهم", "ناخن"],
        ["سؤال سالم", "الف", "ب", "ج", "د", "ب",
         "توضیح سالم.", "فصل ۲", "آسان", "دهم", "ناخن"],
        ["", "الف", "ب", "ج", "د", "ب",  # no stem at all
         "توضیح.", "فصل ۱", "متوسط", "دهم", "ناخن"],
    ]
    res = parse_excel_questions(_xlsx_bytes(FA_HEADERS, rows),
                                "bank.xlsx",
                                defaults={"grade": "دهم", "subject": "ناخن",
                                          "chapter": "عمومی"})
    assert res["counts"] == {"parsed": 3, "accepted": 1, "rejected": 2}
    keyless, stemless = res["rejected"]
    assert keyless["row"] == 2
    assert "error" in keyless
    assert keyless["question_text"] == "سؤال بدون جواب"
    assert keyless["options"] == ["الف۱", "ب۱", "ج۱", "د۱"]
    assert keyless["chapter"] == "فصل ۱"
    assert keyless["source_page"] is None
    assert keyless["difficulty"] == "medium"
    assert keyless["explanation"] == "توضیح دارد."
    # A row rejected for a missing stem keeps the old two-field shape.
    assert stemless == {"row": 4, "error": stemless["error"]}
    assert set(stemless) == {"row", "error"}

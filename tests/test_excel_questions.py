"""Mini App Phase 2.3 — Excel question banks and Excel-as-book.

Covers app/excel_questions.py (question-bank .xlsx import), app/extract/
xlsx.py (a workbook read as a book), and the /api/exam-questions .xlsx
branch plus the /api/extract image branch in app/main.py. No real AI
calls: difficulty classification falls back to «medium» with a visible
warning when no provider is configured.
"""

import io
import time

import openpyxl
import pytest

from app.excel_questions import ExcelQuestionsError, parse_excel_questions
from app.exam_questions import validate_miniapp_question

DEFAULTS = {"grade": "دهم", "subject": "ناخن", "chapter": "عمومی"}

FA_HEADERS = ["سوال", "گزینه الف", "گزینه ب", "گزینه ج", "گزینه د",
              "پاسخ صحیح", "توضیح تشریحی", "فصل", "سختی", "پایه", "درس"]

EN_HEADERS = ["question", "option_a", "option_b", "option_c", "option_d",
              "correct", "explanation", "chapter", "difficulty", "grade",
              "subject"]


def _xlsx_bytes(headers, rows):
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "بانک سؤال"
    ws.append(headers)
    for row in rows:
        ws.append(row)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


# A real fixture: valid rows (letter key, full-text key, English headers)
# plus invalid rows (no correct answer, no explanation).
FA_ROWS = [
    ["کدام لایه محافظ ناخن است؟", "کوتیکول", "ماتریکس", "بستر", "ریشه",
     "الف", "کوتیکول لایهٔ محافظ است.", "فصل ۱", "آسان", "دهم", "ناخن"],
    ["سؤال بدون جواب", "الف۱", "ب۱", "ج۱", "د۱", "",
     "توضیح دارد.", "فصل ۱", "متوسط", "دهم", "ناخن"],
    ["سؤال بدون توضیح", "الف۲", "ب۲", "ج۲", "د۲", "ب",
     "", "فصل ۱", "سخت", "دهم", "ناخن"],
    ["کدام ابزار برای سوهان‌کشی مناسب است؟", "سوهان فلزی", "سوهان چوبی",
     "سوهان شیشه‌ای", "قیچی", "سوهان شیشه‌ای",
     "سوهان شیشه‌ای لبه را صاف می‌کند.", "فصل ۲", "دشوار", "دهم", "ناخن"],
]

EN_ROWS = [
    ["What is 2+2?", "3", "4", "5", "6", "4", "Four.", "Ch 1", "easy",
     "10", "Math"],
]


def test_parse_excel_fa_headers():
    res = parse_excel_questions(_xlsx_bytes(FA_HEADERS, FA_ROWS),
                                "bank.xlsx", defaults=DEFAULTS)
    assert res["mode"] == "excel"
    assert res["counts"] == {"parsed": 4, "accepted": 2, "rejected": 2}
    q1, q2 = res["questions"]
    assert q1["correct_option"] == "A" and q1["difficulty"] == "easy"
    assert q1["answer_source"] == "excel"
    assert q2["correct_option"] == "C" and q2["difficulty"] == "hard"
    assert q2["chapter"] == "فصل ۲"
    assert all(validate_miniapp_question(q) is None
               for q in res["questions"])
    assert res["rejected"][0]["row"] == 3  # no correct answer
    assert res["rejected"][1]["row"] == 4  # no explanation


def test_parse_excel_en_headers():
    res = parse_excel_questions(_xlsx_bytes(EN_HEADERS, EN_ROWS),
                                "bank-en.xlsx", defaults=DEFAULTS)
    assert res["counts"]["accepted"] == 1
    q = res["questions"][0]
    assert q["correct_option"] == "D"  # full option text "4"
    assert q["difficulty"] == "easy"


def test_parse_excel_unknown_difficulty_warns():
    rows = [["سؤال با سختی عجیب", "الف", "ب", "ج", "د", "ب",
             "توضیح.", "فصل ۱", "نامشخص", "دهم", "ناخن"]]
    res = parse_excel_questions(_xlsx_bytes(FA_HEADERS, rows),
                                "bank.xlsx", defaults=DEFAULTS,
                                provider=None)
    assert res["counts"]["accepted"] == 1
    assert res["questions"][0]["difficulty"] == "medium"
    assert len(res["warnings"]) == 1
    assert res["warnings"][0]["row"] == 2


def test_parse_excel_no_header():
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(["foo", "bar"])
    ws.append([1, 2])
    buf = io.BytesIO()
    wb.save(buf)
    with pytest.raises(ExcelQuestionsError):
        parse_excel_questions(buf.getvalue(), "noheader.xlsx")


def test_extract_xlsx_book(tmp_path):
    from app.extract.xlsx import extract_xlsx

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "فصل اول"
    ws.append(["مقدمه"])
    ws.append(["این یک متن نمونه است."])
    ws.append(["ردیف", "مقدار"])
    ws.append(["الف", "۱"])
    ws.append(["ب", "۲"])
    path = tmp_path / "book.xlsx"
    wb.save(path)
    res = extract_xlsx(path, tmp_path)
    assert res["filetype"] == "xlsx"
    assert res["stats"]["pages"] == 1
    assert res["stats"]["tables"] == 1
    assert res["stats"]["words"] > 0
    kinds = [b["type"] for b in res["pages"][0]["blocks"]]
    assert kinds == ["heading", "text", "table"]


# ---------------------------------------------------------------------------
# API endpoints (TestClient; same isolated-jobs pattern as
# tests/test_exam_questions.py)
# ---------------------------------------------------------------------------

def _wait_done(client, job_id, timeout=60):
    deadline = time.time() + timeout
    while time.time() < deadline:
        s = client.get(f"/api/jobs/{job_id}").json()
        if s["status"] == "done":
            return s
        if s["status"] == "error":
            raise AssertionError(f"job failed: {s}")
        time.sleep(0.3)
    raise AssertionError(f"job {job_id} timed out")


@pytest.fixture()
def isolated_jobs(tmp_path, monkeypatch):
    import app.main as main_mod

    jobs_dir = tmp_path / "jobs"
    jobs_dir.mkdir()
    monkeypatch.setattr(main_mod, "JOBS_DIR", jobs_dir)
    monkeypatch.setattr(main_mod, "BASE_DIR", tmp_path)
    yield jobs_dir
    main_mod.jobs.clear()


def test_endpoint_excel_questions(isolated_jobs):
    from fastapi.testclient import TestClient
    from app.main import app

    data = _xlsx_bytes(FA_HEADERS, FA_ROWS)
    with TestClient(app) as client:
        r = client.post("/api/exam-questions",
                        data={"mode": "excel", "grade": "دهم",
                              "subject": "ناخن", "chapter": "عمومی"},
                        files={"file": ("bank.xlsx", data,
                                        "application/vnd.openxmlformats-"
                                        "officedocument.spreadsheetml.sheet")})
        assert r.status_code == 200, r.text
        job_id = r.json()["job_id"]
        _wait_done(client, job_id)
        q = client.get(f"/api/jobs/{job_id}/exam-questions")
        assert q.status_code == 200, q.text
        body = q.json()
        assert body["mode"] == "excel"
        assert body["counts"]["accepted"] == 2
        assert body["counts"]["rejected"] == 2
        assert body["questions"][0]["answer_source"] == "excel"
        assert all(validate_miniapp_question(x) is None
                   for x in body["questions"])
        summary = client.get(f"/api/jobs/{job_id}").json()
        assert summary["exam_questions"]["accepted"] == 2


def test_endpoint_xls_rejected(isolated_jobs):
    """The old binary .xls is unsupported — a clear 400, not a crash."""
    from fastapi.testclient import TestClient
    from app.main import app

    with TestClient(app) as client:
        r = client.post("/api/exam-questions",
                        data={"mode": "excel"},
                        files={"file": ("bank.xls", b"\xd0\xcf\x11\xe0",
                                        "application/vnd.ms-excel")})
        assert r.status_code == 400, r.text
        assert "xls" in r.text.lower() or "Unsupported" in r.text


def test_endpoint_extract_image_page(isolated_jobs):
    """An image-page book: /api/extract wraps the photo into a PDF and
    the job completes (empty text without OCR is still a done job)."""
    from PIL import Image
    from fastapi.testclient import TestClient
    from app.main import app

    buf = io.BytesIO()
    Image.new("RGB", (200, 100), "white").save(buf, format="PNG")
    with TestClient(app) as client:
        r = client.post("/api/extract",
                        files={"file": ("page.png", buf.getvalue(),
                                        "image/png")})
        assert r.status_code == 200, r.text
        job_id = r.json()["job_id"]
        _wait_done(client, job_id)
        res = client.get(f"/api/jobs/{job_id}/result")
        assert res.status_code == 200, res.text
        assert res.json()["stats"]["pages"] >= 1

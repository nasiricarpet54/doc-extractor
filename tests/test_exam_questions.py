"""Tests for the exam-question module (Mini App Phase 2).

The parser tests run against the REAL Ziba-Amooz hairdresser exam text
(818 questions, ~/workspace/ziba-amooz/hairdresser/questions.txt) when it
is present, plus small synthetic fixtures so the suite still runs without
that file. AI calls are never made in these tests: generation and
explanation paths are covered with a stub provider.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.exam_questions import (
    build_exam_questions,
    parse_exam_text,
    parse_key_text,
    validate_miniapp_question,
    _chunk_with_pages,
)

REAL_TXT = Path("/home/hatch/workspace/ziba-amooz/hairdresser/questions.txt")


def _result_from_text(text: str) -> dict:
    pages = []
    for i, p in enumerate(text.split("\f"), start=1):
        blocks = [{"type": "text", "text": ln}
                  for ln in p.split("\n") if ln.strip()]
        pages.append({"page": i, "blocks": blocks})
    return {"filename": "questions.txt", "pages": pages, "images": []}


SAMPLE = """آزمون دانشی
-1 منظور از بهداشت فردی ................................ است.
الف - استحمام و تعویض دکوراسیون منزل
ب - استحمام ، نظافت محل کار و تغذیه سالم
ج - نظافت محل کار و تغییر آن هر دو سال
د - تغذیه نامناسب
-2 کدام بخش از بدن در بیماری ایدز مورد حمله قرار می گیرد ؟
الف - سلول ها و بافت ها
ب - سیستم عصبی
ج - مغز و استخوان
د - سیستم دفاعی بدن
پاسخنامه
1-ب 2-د
"""


def test_parse_sample_with_key():
    rows, rejected = parse_exam_text(_result_from_text(SAMPLE))
    assert rejected == []
    assert len(rows) == 2
    assert rows[0]["number"] == 1
    assert rows[0]["correct_option"] == "B"
    assert rows[0]["option_b"].startswith("استحمام ،")
    assert rows[1]["number"] == 2
    assert rows[1]["correct_option"] == "D"
    assert rows[1]["source_page"] == 1


def test_parse_key_text_variants():
    assert parse_key_text("1-ب 2-الف 3-ج 10. D") == {1: "B", 2: "A", 3: "C", 10: "D"}
    assert parse_key_text('{"1": "ب", "2": "الف"}') == {1: "B", 2: "A"}
    assert parse_key_text("۲: الف\n۳: ج") == {2: "A", 3: "C"}
    assert parse_key_text("") == {}


def test_parse_options_with_content_before_dash():
    # "الف RF -" means the option is "RF"; "الف 3 - الیه" means "3 الیه".
    text = ("-28 در چه سری از رنگ ها قرمزی زیادتر است؟\n"
            "الف RF -\nب R -\nج M -\nد G -\n"
            "-29 پوست از چند لایه تشکیل شده است؟\n"
            "الف 3 - لایه\nب 2 - لایه\nج 5 - لایه\nد 4 - لایه\n")
    rows, rejected = parse_exam_text(_result_from_text(text))
    assert rejected == []
    assert rows[0]["options"] == ["RF", "R", "M", "G"]
    assert rows[1]["options"] == ["3 لایه", "2 لایه", "5 لایه", "4 لایه"]


def test_parse_latin_prefix_question():
    text = ("PH -13 چیست ؟\n"
            "الف - معیاری است برای اندازه گیری خاصیت اسیدی\n"
            "ب - معیاری است برای اندازه گیری خاصیت قلیایی\n"
            "ج - وزن یک تیوپ رنگی\n"
            "د - هیچ کدام\n")
    rows, rejected = parse_exam_text(_result_from_text(text))
    assert rejected == []
    assert rows[0]["number"] == 13
    assert rows[0]["question_text"].startswith("PH")


def test_parse_bare_number_layout():
    # "451" then a lone "-" line then the stem (real PDF layout quirk).
    text = ("-450 سؤال قبل؟\n"
            "الف - یک\nب - دو\nج - سه\nد - چهار\n"
            "451\n-\nPH\nبه چند واحد تقسیم می شود؟\n"
            "الف- 7 واحد\nب- 15 واحد\nج- 10 واحد\nد- 14 واحد\n")
    rows, rejected = parse_exam_text(_result_from_text(text))
    assert rejected == []
    assert [r["number"] for r in rows] == [450, 451]
    assert rows[1]["question_text"].startswith("PH")
    assert rows[1]["options"] == ["7 واحد", "15 واحد", "10 واحد", "14 واحد"]


def test_parse_key_word_inside_option_is_not_a_key_section():
    # "کلید دستگاه" inside an option must not open a key section.
    text = ("-158 برای جلوگیری از آتش سوزی چه کاری باید انجام داد؟\n"
            "الف - کلید دستگاه را در حالت خاموش قرار داده\n"
            "ب - دو شاخه وسایل برقی را از پریز بکشید\n"
            "ج - دستگاه را در حالت خاموش قرار دهید\n"
            "د - دوشاخه را از پریز نکشید\n")
    rows, rejected = parse_exam_text(_result_from_text(text))
    assert rejected == []
    assert len(rows) == 1
    assert rows[0]["options"][0].startswith("کلید دستگاه")


TOURISM_SAMPLE = """سوالات شایستگی 1 کلیات و مفاهیم پایه صنعت گردشگری
سوالات آسان
کدام یک از موارد زیر جزو تعاریف گردشگری نیست؟
الف) فعالیت‌هایی که افراد برای مدتی کمتر از یک سال انجام می‌دهند.
ب) فعالیت‌هایی که افراد به قصد اشتغال در مقصد انجام می‌دهند.
ج) فعالیت‌هایی که افراد برای اهداف مختلف انجام می‌دهند.
د) فعالیت‌هایی که افراد در خارج از محل زندگی خود انجام می‌دهند.
کدام یک از موارد زیر جزو جاذبه‌های طبیعی محسوب نمی‌شود؟
الف) کوه دماوند
ب) کویر لوت
ج) موزه ملی ایران
د) جنگل‌های هیرکانی
سوالات متوسط
کدام یک از موارد زیر جزو خدمات کلیدی گردشگری محسوب می‌شود؟
الف) خدمات حمل و نقل
ب) تولید صنایع دستی
ج) کشاورزی
د) استخراج معادن
پاسخنامه
ب
ج
الف
سوالات شایستگی 2 بررسی ویژگی های جغرافیایی ایران
سطح سخت
کدام گزینه درباره اقلیم ایران درست است؟
الف) سراسر کشور گرم و خشک است.
ب) تنوع اقلیمی گسترده‌ای دارد.
ج) فقط دو فصل دارد.
د) بارندگی در همه جا یکسان است.
کدام گزینه درباره دریای خزر درست نیست؟
الف) بزرگ‌ترین دریاچه جهان است.
ب) آب آن شیرین است.
ج) در شمال ایران قرار دارد.
د) سواحل آن گردشگری است.
پاسخنامه
ب
"""


def test_parse_unnumbered_tourism_style():
    """Tourism-book layout: unnumbered stems, «الف)» options on their
    own lines, a bare-letter «پاسخنامه» per section (positional), and
    difficulty + chapter from the headings. The second section's key
    is one letter short: its tail question parses but has no answer —
    it must be rejected at build time, never guessed."""
    rows, rejected = parse_exam_text(_result_from_text(TOURISM_SAMPLE))
    assert rejected == []
    assert len(rows) == 5
    assert [r["number"] for r in rows] == [1, 2, 3, 4, 5]
    assert [r["correct_option"] for r in rows] == ["B", "C", "A", "B", None]
    assert [r["difficulty"] for r in rows] == ["easy", "easy", "medium",
                                               "hard", "hard"]
    assert [r["chapter"] for r in rows] == [
        "کلیات و مفاهیم پایه صنعت گردشگری"] * 3 + [
        "بررسی ویژگی های جغرافیایی ایران"] * 2
    # No ")" left in the options: "الف) ..." means the text after ")".
    assert rows[0]["option_a"] == ("فعالیت‌هایی که افراد برای مدتی کمتر "
                                   "از یک سال انجام می‌دهند.")
    assert rows[0]["option_b"].startswith("فعالیت‌هایی که افراد به قصد")
    # Build: the keyless tail question is rejected, never guessed.
    out = build_exam_questions(
        _result_from_text(TOURISM_SAMPLE),
        {"mode": "extract", "grade": "—", "subject": "گردشگری",
         "chapter": "مقدمه"}, provider=None)
    assert out["counts"]["parsed"] == 5
    assert out["counts"]["accepted"] == 4
    assert out["counts"]["rejected"] == 1
    assert out["rejected"][0]["error"] == "no answer key for this question"
    assert out["counts"]["without_explanation"] == 4
    assert [q["difficulty"] for q in out["questions"]] == [
        "easy", "easy", "medium", "hard"]
    assert [q["chapter"] for q in out["questions"]] == [
        "کلیات و مفاهیم پایه صنعت گردشگری"] * 3 + [
        "بررسی ویژگی های جغرافیایی ایران"]


def test_parse_bare_options_section7_style():
    """Section 7 of the tourism book: stem + 4 bare option lines (no
    markers), digit keys (1-4) under a difficulty sub-heading inside
    the key section, and a «--- صفحهٔ N ---» marker mid-question that
    must be skipped, never eaten as an option."""
    text = ("سوالات شایستگی 7 بررسی معماری ایران از دیدگاه گردشگری\n"
            "سوالات آسان:\n"
            "کدام گزینه، تعریفی نادرست از معماری ارائه می‌دهد؟\n"
            "هنر طراحی و ساخت فضاهای زیستی\n"
            "زبانی برای بیان زیبایی‌شناسی\n"
            "تلفیقی از تکنیک و هنر\n"
            "هنری که صرفاً به زیبایی می‌پردازد\n"
            "کدام عنصر معماری، ویژگی بارز سبک هخامنشی است؟\n"
            "ستون‌های بلند و سرستون‌های تزئینی\n"
            "گنبدهای خشتی\n"
            "--- صفحهٔ 219 ---\n"
            "آیینه‌کاری‌های خیره‌کننده\n"
            "حیاط مرکزی\n"
            "پاسخنامه:\n"
            "سوالات آسان:\n"
            "4\n"
            "1\n")
    rows, rejected = parse_exam_text(_result_from_text(text))
    assert rejected == []
    assert len(rows) == 2
    assert [r["number"] for r in rows] == [1, 2]
    assert [r["correct_option"] for r in rows] == ["D", "A"]
    assert [r["difficulty"] for r in rows] == ["easy", "easy"]
    assert [r["chapter"] for r in rows] == [
        "بررسی معماری ایران از دیدگاه گردشگری"] * 2
    assert rows[0]["options"] == [
        "هنر طراحی و ساخت فضاهای زیستی",
        "زبانی برای بیان زیبایی‌شناسی",
        "تلفیقی از تکنیک و هنر",
        "هنری که صرفاً به زیبایی می‌پردازد"]
    assert rows[1]["options"] == [
        "ستون‌های بلند و سرستون‌های تزئینی",
        "گنبدهای خشتی",
        "آیینه‌کاری‌های خیره‌کننده",
        "حیاط مرکزی"]


def test_parse_option_paren_separator():
    # "الف) تهران" is "تهران" (the ")" is a separator, not content);
    # the book's typo "ب(" is tolerated the same way.
    text = ("کدام گزینه درست است؟\n"
            "الف) یک\nب) دو\nج) سه\nد) چهار\n"
            "کدام گزینه نادرست است؟\n"
            "الف) پنج\nب( شش\nج) هفت\nد) هشت\n")
    rows, rejected = parse_exam_text(_result_from_text(text))
    assert rejected == []
    assert rows[0]["options"] == ["یک", "دو", "سه", "چهار"]
    assert rows[1]["options"] == ["پنج", "شش", "هفت", "هشت"]


def test_build_extract_returns_all_questions():
    """Extract mode returns every printed question — the count cap is
    for generate mode only (each batch is an AI call). Asking for 8
    must still return all 12 parsed rows here."""
    lines = ["سوالات شایستگی 1 بخش یک"]
    for i in range(1, 13):
        lines.append(f"سؤال شماره {i} کدام گزینه درست است؟")
        lines += ["الف) یک", "ب) دو", "ج) سه", "د) چهار"]
    lines.append("پاسخنامه")
    lines += ["ب"] * 12
    out = build_exam_questions(
        _result_from_text("\n".join(lines)),
        {"mode": "extract", "grade": "—", "subject": "گردشگری",
         "chapter": "مقدمه", "count": 8}, provider=None)
    assert out["counts"] == {"parsed": 12, "accepted": 12, "rejected": 0,
                             "without_explanation": 12, "descriptive": 0,
                             "hidden_keys": 0, "underline_keys": 0,
                             "bold_keys": 0, "color_keys": 0,
                             "hidden_key_ambiguous": 0,
                             "underline_ambiguous": 0}
    assert len(out["questions"]) == 12
    assert all(q["correct_option"] == "B" for q in out["questions"])
    assert all(q["chapter"] == "بخش یک" for q in out["questions"])
    assert all(q["difficulty"] == "medium" for q in out["questions"])


def test_validate_miniapp_question_requires_correct_and_explanation():
    good = {"grade": "—", "subject": "ناخن", "chapter": "فصل ۱",
            "difficulty": "medium", "question_text": "س؟",
            "option_a": "۱", "option_b": "۲", "option_c": "۳", "option_d": "۴",
            "correct_option": "B", "explanation": "چون ب درست است.",
            "image_url": None, "source_page": 1}
    assert validate_miniapp_question(good) is None
    no_correct = dict(good, correct_option=None)
    assert validate_miniapp_question(no_correct)
    no_expl = dict(good, explanation="  ")
    assert validate_miniapp_question(no_expl)
    # Extract mode: a row without an explanation is still insertable —
    # the explanation is best-effort AI there, not a rejection reason.
    assert validate_miniapp_question(no_expl, require_explanation=False) is None
    # ... but a missing correct answer is still rejected in extract mode.
    assert validate_miniapp_question(no_correct, require_explanation=False)
    dup_opts = dict(good, option_d="۱")
    assert validate_miniapp_question(dup_opts)
    bad_diff = dict(good, difficulty="very hard")
    assert validate_miniapp_question(bad_diff)


def test_build_extract_no_provider_accepts_without_explanation():
    """Extract with NO AI provider: parsing is deterministic, so the
    rows are accepted with an empty explanation and the job can finish
    ``done`` — no AI call is needed for completion."""
    result = _result_from_text(SAMPLE)
    out = build_exam_questions(result, {"mode": "extract", "grade": "—",
                                        "subject": "ناخن", "chapter": "فصل ۱"},
                               provider=None)
    assert out["mode"] == "extract"
    assert out["counts"]["parsed"] == 2
    assert out["counts"]["accepted"] == 2
    assert out["counts"]["rejected"] == 0
    assert out["counts"]["without_explanation"] == 2
    assert out["rejected"] == []
    assert all(q["explanation"] == "" for q in out["questions"])
    assert all(validate_miniapp_question(q, require_explanation=False) is None
               for q in out["questions"])
    # ... but the strict (generate) validation still rejects them.
    assert all(validate_miniapp_question(q) for q in out["questions"])


def test_build_extract_all_providers_dead_accepts_without_explanation(monkeypatch):
    """Extract with an all-failing provider list: the explanation
    batch raises the all-fail reason, and the extract path must catch
    it — the job still completes with the rows accepted."""
    import app.exam_questions as eq
    from app.ai_provider import AIProviderError

    def fake_explain(provider, rows):
        err = AIProviderError("سهمیهٔ همهٔ ارائه‌دهنده‌ها تمام شد: "
                              "gemini: سهمیه تمام شده است")
        err.all_failed = True
        raise eq.ExamQuestionsError(str(err))

    monkeypatch.setattr(eq, "_explain_batch", fake_explain)
    out = build_exam_questions(
        _result_from_text(SAMPLE),
        {"mode": "extract", "grade": "—", "subject": "ناخن", "chapter": "فصل ۱"},
        provider=object())
    assert out["counts"]["accepted"] == 2
    assert out["counts"]["rejected"] == 0
    assert out["counts"]["without_explanation"] == 2


def test_build_extract_dead_ai_classify_falls_back(monkeypatch):
    """Extract where AI classification would be needed (chapter not
    supplied) but every provider is dead: the job still completes —
    classification falls back to the supplied values + «عمومی»."""
    import app.exam_questions as eq
    from app.ai_provider import AIProviderError, Provider

    def fake_fallback(providers, system, user, temperature=0.2, timeout=120.0):
        err = AIProviderError("سهمیهٔ همهٔ ارائه‌دهنده‌ها تمام شد: "
                              "gemini: سهمیه تمام شده است")
        err.all_failed = True
        raise err

    monkeypatch.setattr(eq, "complete_with_fallback", fake_fallback)
    providers = [Provider(id="gemini", label="g", transport="gemini",
                          base_url="https://x", api_key="sk-test-1",
                          model="m")]
    out = build_exam_questions(
        _result_from_text(SAMPLE),
        {"mode": "extract", "grade": "—", "subject": "ناخن"},
        providers)
    assert out["counts"]["accepted"] == 2
    assert out["counts"]["without_explanation"] == 2
    assert out["chapter"] == "عمومی"
    assert "sk-test-1" not in json.dumps(out, ensure_ascii=False)


def test_build_extract_with_stub_explanations():
    import app.exam_questions as eq

    def fake_explain(provider, rows):
        return {r["number"]: f"توضیح سؤال {r['number']}" for r in rows}

    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(eq, "_explain_batch", fake_explain)
    try:
        out = build_exam_questions(
            _result_from_text(SAMPLE),
            {"mode": "extract", "grade": "—", "subject": "ناخن", "chapter": "فصل ۱"},
            provider=object())
    finally:
        monkeypatch.undo()
    assert out["counts"]["accepted"] == 2
    assert out["counts"]["rejected"] == 0
    q = out["questions"][0]
    assert q["correct_option"] == "B"
    assert q["explanation"].startswith("توضیح")
    assert validate_miniapp_question(q) is None


def test_chapter_spans_same_page():
    """Two «فصل» headings on one page are two chapters (the page-range
    split drops the second one)."""
    import app.exam_questions as eq
    result = {"filename": "book.docx", "pages": [
        {"page": 1, "blocks": [
            {"type": "heading", "text": "کتاب نمونه"},
            {"type": "heading", "text": "فصل ۱: بهداشت فردی"},
            {"type": "text", "text": "بهداشت یعنی نظافت بدن."},
            {"type": "heading", "text": "فصل ۲: پوست"},
            {"type": "text", "text": "پوست سه لایه دارد."},
        ]}]}
    spans = eq._chapter_spans(result)
    assert [s["title"] for s in spans] == ["فصل ۱: بهداشت فردی", "فصل ۲: پوست"]
    assert spans[0]["segments"][0][1].startswith("بهداشت")
    assert spans[1]["segments"][0][1].startswith("پوست")


def test_build_generate_from_book_spans(monkeypatch):
    """The book path: per-chapter generation from the book's own text,
    with a stubbed AI batch (no real Gemini call)."""
    import app.exam_questions as eq

    def fake_complete(provider, system, user, temperature=0.2, timeout=120.0):
        import json as _json
        return _json.dumps([{
            "q_type": "MCQ", "difficulty": "EASY",
            "question_text": "بهداشت فردی یعنی چه؟",
            "options": ["نظافت بدن", "خواب زیاد", "غذای چرب", "هیچ‌کدام"],
            "correct_option": "1", "explanation": "بهداشت فردی یعنی نظافت بدن.",
            "needs_image": False, "image_prompt": ""}], ensure_ascii=False)

    monkeypatch.setattr(eq, "complete", fake_complete)
    result = {"filename": "book.docx", "pages": [
        {"page": 1, "blocks": [
            {"type": "heading", "text": "فصل ۱: بهداشت فردی"},
            {"type": "text", "text": "بهداشت فردی یعنی رعایت نظافت بدن، شست‌وشوی منظم دست‌ها و تغذیهٔ سالم. " * 20},
            {"type": "heading", "text": "فصل ۲: پوست"},
            {"type": "text", "text": "پوست از سه لایه تشکیل شده است: اپیدرم، درم و هیپودرم. " * 20},
        ]}]}
    out = build_exam_questions(result, {"mode": "generate", "grade": "—",
                                        "subject": "ناخن", "count": 2},
                               provider=object())
    assert out["counts"]["accepted"] == 2
    assert {q["chapter"] for q in out["questions"]} == {"فصل ۱: بهداشت فردی", "فصل ۲: پوست"}
    assert all(validate_miniapp_question(q) is None for q in out["questions"])


def test_interleave_by_difficulty():
    import app.exam_questions as eq
    rows = [{"difficulty": d} for d in
            ["easy", "easy", "easy", "medium", "medium", "medium", "hard", "hard"]]
    got = [r["difficulty"] for r in eq._interleave_by_difficulty(rows)]
    assert got == ["easy", "medium", "hard", "easy", "medium", "hard",
                   "easy", "medium"]
    # Taking the first 4 of an interleaved batch keeps the mix.
    assert got[:4].count("easy") == 2
    assert got[:4].count("medium") == 1
    assert got[:4].count("hard") == 1


def test_chunk_with_pages_tracks_source_page():
    pages = [{"page": 1, "blocks": [{"type": "text", "text": "الف " * 500}]},
             {"page": 2, "blocks": [{"type": "text", "text": "ب " * 500}]},
             {"page": 3, "blocks": [{"type": "text", "text": "ج " * 500}]}]
    chunks = _chunk_with_pages(pages, size=800, overlap=100)
    assert chunks
    assert chunks[0]["start_page"] == 1
    assert all(c["start_page"] in (1, 2, 3) for c in chunks)
    assert chunks[-1]["start_page"] == 3


@pytest.mark.skipif(not REAL_TXT.exists(), reason="real exam text not present")
def test_parse_real_818_exam():
    """The real hairdresser exam: all 818 questions parse with 4 options."""
    result = _result_from_text(REAL_TXT.read_text(encoding="utf-8"))
    rows, rejected = parse_exam_text(result)
    assert rejected == []
    assert len(rows) == 818
    assert [r["number"] for r in rows] == list(range(1, 819))
    assert all(len(r["options"]) == 4 for r in rows)
    # every option non-empty
    assert all(all(o.strip() for o in r["options"]) for r in rows)


# ---------------------------------------------------------------------------
# API endpoints (TestClient, AI stubbed — no real Gemini call)
# ---------------------------------------------------------------------------

def _wait_done(client, job_id, timeout=60):
    import time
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


@pytest.fixture()
def stub_ai(monkeypatch):
    """Fake explanations so extract jobs complete without Gemini."""
    import app.exam_questions as eq

    def fake_explain(provider, rows):
        return {r["number"]: f"توضیح سؤال {r['number']}" for r in rows}

    monkeypatch.setattr(eq, "_explain_batch", fake_explain)


def test_endpoint_extract_file(isolated_jobs, stub_ai):
    from fastapi.testclient import TestClient
    from app.main import app

    with TestClient(app) as client:
        r = client.post("/api/exam-questions",
                        data={"mode": "extract", "grade": "—",
                              "subject": "ناخن", "chapter": "فصل ۱",
                              "key_text": "1-ب 2-د"},
                        files={"file": ("exam.txt", SAMPLE.encode("utf-8"),
                                        "text/plain")})
        assert r.status_code == 200, r.text
        job_id = r.json()["job_id"]
        _wait_done(client, job_id)
        q = client.get(f"/api/jobs/{job_id}/exam-questions")
        assert q.status_code == 200, q.text
        body = q.json()
        assert body["mode"] == "extract"
        assert body["counts"]["accepted"] == 2
        assert body["counts"]["rejected"] == 0
        assert body["questions"][0]["correct_option"] == "B"
        assert body["questions"][0]["explanation"]
        assert all(validate_miniapp_question(x) is None
                   for x in body["questions"])


def test_endpoint_extract_no_providers_reaches_done(isolated_jobs):
    """Extract with NO providers at all (no stub_ai fixture, no env
    keys): the job still reaches ``done``, the payload carries
    ``mode`` + ``counts`` with ``without_explanation``, and the job
    summary carries the same counts for the Mini App Worker."""
    from fastapi.testclient import TestClient
    from app.main import app

    with TestClient(app) as client:
        r = client.post("/api/exam-questions",
                        data={"mode": "extract", "grade": "—",
                              "subject": "ناخن", "chapter": "فصل ۱",
                              "key_text": "1-ب 2-د"},
                        files={"file": ("exam.txt", SAMPLE.encode("utf-8"),
                                        "text/plain")})
        assert r.status_code == 200, r.text
        job_id = r.json()["job_id"]
        status = _wait_done(client, job_id)
        assert status["status"] == "done"
        summary = status.get("exam_questions") or {}
        assert summary.get("status") == "done"
        assert summary.get("mode") == "extract"
        assert summary.get("without_explanation") == 2
        assert (summary.get("counts") or {}).get("without_explanation") == 2
        body = client.get(f"/api/jobs/{job_id}/exam-questions").json()
        assert body["mode"] == "extract"
        assert body["counts"] == {"parsed": 2, "accepted": 2,
                                  "rejected": 0, "without_explanation": 2,
                                  "descriptive": 0, "hidden_keys": 0,
                                  "underline_keys": 0, "bold_keys": 0,
                                  "color_keys": 0,
                                  "hidden_key_ambiguous": 0,
                                  "underline_ambiguous": 0}
        assert all(q["explanation"] == "" for q in body["questions"])
        assert all(validate_miniapp_question(q, require_explanation=False)
                   is None for q in body["questions"])


def test_status_fast_while_exam_job_runs(tmp_path):
    """SLOW_MSG check (measured, not assumed): while an exam job is
    stuck in a slow AI step, GET /api/jobs/{id} must still answer
    fast. The job runners are sync functions, so Starlette runs them
    in the threadpool; the status endpoint is async and only reads the
    job dict — a 6s wait inside the explanation call must not slow any
    status poll past 2s.

    NOTE: this cannot be measured through TestClient — Starlette
    awaits background tasks before the POST response returns, so the
    job is already ``done`` before the first poll. It runs against a
    real uvicorn subprocess plus a stub AI server that sleeps 6s
    before answering one chat-completions call."""
    import http.server
    import os
    import socket
    import subprocess
    import sys
    import threading
    import time as _time

    import httpx

    class SlowHandler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            self.rfile.read(length)
            _time.sleep(6)
            body = json.dumps({"choices": [{"message": {"content": json.dumps([
                {"number": 1, "explanation": "توضیح یک"},
                {"number": 2, "explanation": "توضیح دو"}],
                ensure_ascii=False)}}]}, ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    def free_port():
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            return s.getsockname()[1]

    stub_port = free_port()
    stub = http.server.ThreadingHTTPServer(("127.0.0.1", stub_port),
                                           SlowHandler)
    threading.Thread(target=stub.serve_forever, daemon=True).start()
    api_port = free_port()
    jobs_dir = tmp_path / "live-jobs"
    jobs_dir.mkdir()
    env = dict(os.environ, DOC_EXTRACTOR_JOBS_DIR=str(jobs_dir))
    root = Path(__file__).resolve().parent.parent
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app",
         "--host", "127.0.0.1", "--port", str(api_port)],
        cwd=str(root), env=env,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        base = f"http://127.0.0.1:{api_port}"
        # trust_env=False: this VM's NO_PROXY holds "[::1]", which
        # httpx 0.28.1 cannot parse as a URL pattern at Client()
        # construction time. All traffic here is loopback anyway.
        with httpx.Client(timeout=30, trust_env=False) as client:
            deadline = _time.time() + 20
            while _time.time() < deadline:
                try:
                    if client.get(f"{base}/api/jobs/nope").status_code == 404:
                        break
                except httpx.ConnectError:
                    pass
                _time.sleep(0.2)
            else:
                raise AssertionError("uvicorn did not start")
            providers = json.dumps([{"id": "slow", "type": "custom",
                                     "api_key": "sk-test-slow",
                                     "base_url": f"http://127.0.0.1:{stub_port}",
                                     "model": "m"}])
            r = client.post(f"{base}/api/exam-questions",
                            data={"mode": "extract", "grade": "—",
                                  "subject": "ناخن", "chapter": "فصل ۱",
                                  "key_text": "1-ب 2-د",
                                  "ai_providers": providers},
                            files={"file": ("exam.txt", SAMPLE.encode("utf-8"),
                                            "text/plain")})
            assert r.status_code == 200, r.text
            job_id = r.json()["job_id"]
            latencies: list[float] = []
            saw_processing = False
            deadline = _time.time() + 20
            while _time.time() < deadline:
                t0 = _time.monotonic()
                s = client.get(f"{base}/api/jobs/{job_id}").json()
                latencies.append(_time.monotonic() - t0)
                if s["status"] == "processing":
                    saw_processing = True
                if s["status"] == "done":
                    break
                _time.sleep(0.2)
            assert saw_processing, "job never observed in processing state"
            assert latencies, "no status poll ran while the job was running"
            assert max(latencies) < 2.0, \
                f"status GET took {max(latencies):.2f}s while job ran"
            body = client.get(f"{base}/api/jobs/{job_id}/exam-questions").json()
            assert body["counts"]["accepted"] == 2
            # the slow AI did eventually answer, so no row lacks one
            assert body["counts"]["without_explanation"] == 0
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
        stub.shutdown()


def test_endpoint_source_job_id(isolated_jobs, stub_ai, tmp_path):
    """The book path: generate/extract from an already-extracted job."""
    from fastapi.testclient import TestClient
    from app.main import app

    with TestClient(app) as client:
        r = client.post("/api/extract",
                        files={"file": ("exam.txt", SAMPLE.encode("utf-8"),
                                        "text/plain")})
        assert r.status_code == 200, r.text
        src_id = r.json()["job_id"]
        _wait_done(client, src_id)
        r = client.post("/api/exam-questions",
                        data={"mode": "extract", "source_job_id": src_id,
                              "grade": "—", "subject": "ناخن",
                              "chapter": "فصل ۱", "key_text": "1-ب 2-د"})
        assert r.status_code == 200, r.text
        job_id = r.json()["job_id"]
        _wait_done(client, job_id)
        body = client.get(f"/api/jobs/{job_id}/exam-questions").json()
        assert body["counts"]["accepted"] == 2
        assert body["source"]["source_job_id"] == src_id


def test_endpoint_rejects_bad_mode(isolated_jobs):
    from fastapi.testclient import TestClient
    from app.main import app

    with TestClient(app) as client:
        r = client.post("/api/exam-questions",
                        data={"mode": "wrong"},
                        files={"file": ("exam.txt", SAMPLE.encode("utf-8"),
                                        "text/plain")})
        assert r.status_code == 400
        r = client.post("/api/exam-questions", data={"mode": "extract"})
        assert r.status_code == 400
        r = client.get("/api/jobs/nope/exam-questions")
        assert r.status_code == 404


# ---------------------------------------------------------------------------
# Provider lists (0.15.0 AI providers): dispatch, failover, all-fail
# ---------------------------------------------------------------------------

def _book_result():
    return {"filename": "book.docx", "pages": [
        {"page": 1, "blocks": [
            {"type": "heading", "text": "فصل ۱: بهداشت فردی"},
            {"type": "text", "text": "بهداشت فردی یعنی رعایت نظافت بدن، شست‌وشوی منظم دست‌ها و تغذیهٔ سالم. " * 20},
        ]}]}


def _mcq_json():
    return json.dumps([{
        "q_type": "MCQ", "difficulty": "EASY",
        "question_text": "بهداشت فردی یعنی چه؟",
        "options": ["نظافت بدن", "خواب زیاد", "غذای چرب", "هیچ‌کدام"],
        "correct_option": "1", "explanation": "بهداشت فردی یعنی نظافت بدن.",
        "needs_image": False, "image_prompt": ""}], ensure_ascii=False)


def test_call_ai_dispatches_list_via_fallback(monkeypatch):
    """_call_ai with a list goes through complete_with_fallback; with a
    single provider it goes through complete."""
    import app.exam_questions as eq
    from app.ai_provider import AIProviderError, Provider

    seen = {}

    def fake_fallback(providers, system, user, temperature=0.2, timeout=120.0):
        seen["fallback"] = [p.id for p in providers]
        return "via-fallback", "openrouter"

    def fake_complete(provider, system, user, temperature=0.2, timeout=120.0):
        seen["complete"] = provider.id
        return "via-complete"

    monkeypatch.setattr(eq, "complete_with_fallback", fake_fallback)
    monkeypatch.setattr(eq, "complete", fake_complete)
    p1 = Provider(id="gemini", label="g", transport="gemini",
                  base_url="https://x", api_key="sk-test-1", model="m")
    p2 = Provider(id="openrouter", label="o", transport="openai",
                  base_url="https://y", api_key="sk-test-2", model="m")
    assert eq._call_ai([p1, p2], "s", "u") == "via-fallback"
    assert seen["fallback"] == ["gemini", "openrouter"]
    assert eq._call_ai(p1, "s", "u") == "via-complete"
    assert seen["complete"] == "gemini"


def test_build_generate_all_providers_fail_raises(monkeypatch):
    """Generate mode with an all-failing provider list raises
    ExamQuestionsError naming every provider (the job must fail with
    the Persian reason, not return zero questions as 'done')."""
    import app.exam_questions as eq
    from app.ai_provider import AIProviderError, Provider

    def fake_fallback(providers, system, user, temperature=0.2, timeout=120.0):
        err = AIProviderError(
            "سهمیهٔ همهٔ ارائه‌دهنده‌ها تمام شد: gemini: سهمیه تمام شده "
            "است؛ openrouter: سهمیه تمام شده است")
        err.all_failed = True
        raise err

    monkeypatch.setattr(eq, "complete_with_fallback", fake_fallback)
    providers = [
        Provider(id="gemini", label="g", transport="gemini",
                 base_url="https://x", api_key="sk-test-1", model="m"),
        Provider(id="openrouter", label="o", transport="openai",
                 base_url="https://y", api_key="sk-test-2", model="m"),
    ]
    with pytest.raises(eq.ExamQuestionsError) as excinfo:
        build_exam_questions(_book_result(),
                             {"mode": "generate", "grade": "—",
                              "subject": "ناخن", "count": 2},
                             providers)
    msg = str(excinfo.value)
    assert "gemini" in msg and "openrouter" in msg
    assert "سهمیه" in msg
    assert "sk-test-1" not in msg and "sk-test-2" not in msg


def test_build_generate_list_fallback_success(monkeypatch):
    """A list whose first provider fails and second succeeds still
    builds questions (failover inside one call)."""
    import app.exam_questions as eq
    from app.ai_provider import Provider

    calls = []

    def fake_fallback(providers, system, user, temperature=0.2, timeout=120.0):
        calls.append([p.id for p in providers])
        return _mcq_json(), "openrouter"

    monkeypatch.setattr(eq, "complete_with_fallback", fake_fallback)
    providers = [
        Provider(id="gemini", label="g", transport="gemini",
                 base_url="https://x", api_key="sk-test-1", model="m"),
        Provider(id="openrouter", label="o", transport="openai",
                 base_url="https://y", api_key="sk-test-2", model="m"),
    ]
    out = build_exam_questions(_book_result(),
                               {"mode": "generate", "grade": "—",
                                "subject": "ناخن", "chapter": "فصل ۱",
                                "count": 1},
                               providers)
    assert out["counts"]["accepted"] == 1
    assert calls == [["gemini", "openrouter"]]


def test_build_generate_no_provider_accepts_nothing():
    """Generate mode stays strict: with no AI provider it accepts
    nothing (no invented questions, no explanation-less rows) and
    reports the failure as rejected — unlike extract, which completes
    from deterministic parsing alone."""
    out = build_exam_questions(_book_result(),
                               {"mode": "generate", "grade": "—",
                                "subject": "ناخن", "chapter": "فصل ۱",
                                "count": 2},
                               provider=None)
    assert out["mode"] == "generate"
    assert out["counts"]["accepted"] == 0
    assert out["counts"]["without_explanation"] == 0
    assert out["counts"]["rejected"] >= 1
    assert out["questions"] == []


def _wait_status(client, job_id, timeout=60):
    import time
    deadline = time.time() + timeout
    while time.time() < deadline:
        s = client.get(f"/api/jobs/{job_id}").json()
        if s["status"] in ("done", "error"):
            return s
        time.sleep(0.3)
    raise AssertionError(f"job {job_id} timed out")


def test_endpoint_ai_providers_all_fail_is_job_error(isolated_jobs, monkeypatch):
    """POST /api/exam-questions with an ai_providers list whose every
    provider fails: the job ends 'error' and job.error names the
    providers in Persian (the Mini App panel shows it). Uses the book
    path (source_job_id): the file-upload path is an extraction job,
    whose exam failure is recorded on the summary instead."""
    import app.exam_questions as eq
    from app.ai_provider import AIProviderError
    from fastapi.testclient import TestClient
    from app.main import app

    def fake_fallback(providers, system, user, temperature=0.2, timeout=120.0):
        err = AIProviderError(
            "سهمیهٔ همهٔ ارائه‌دهنده‌ها تمام شد: gemini: سهمیه تمام شده "
            "است؛ openrouter: سهمیه تمام شده است")
        err.all_failed = True
        raise err

    monkeypatch.setattr(eq, "complete_with_fallback", fake_fallback)
    providers_json = json.dumps([
        {"id": "gemini", "type": "gemini", "api_key": "sk-test-1",
         "model": "gemini-3-flash-preview"},
        {"id": "openrouter", "type": "openrouter", "api_key": "sk-test-2",
         "model": "openai/gpt-4o-mini"},
    ])
    with TestClient(app) as client:
        r = client.post("/api/extract",
                        files={"file": ("book.txt",
                                        ("بهداشت فردی یعنی رعایت نظافت بدن. " * 40).encode("utf-8"),
                                        "text/plain")})
        assert r.status_code == 200, r.text
        src_id = r.json()["job_id"]
        _wait_done(client, src_id)
        r = client.post("/api/exam-questions",
                        data={"mode": "generate", "source_job_id": src_id,
                              "grade": "—", "subject": "ناخن",
                              "chapter": "فصل ۱", "count": 2,
                              "ai_providers": providers_json})
        assert r.status_code == 200, r.text
        job_id = r.json()["job_id"]
        status = _wait_status(client, job_id)
        assert status["status"] == "error", status
        assert "gemini" in status["error"]
        assert "openrouter" in status["error"]
        assert "سهمیه" in status["error"]
        assert "sk-test-1" not in status["error"]
        assert "sk-test-2" not in status["error"]
        summary = status.get("exam_questions") or {}
        assert summary.get("status") == "error"
        assert "gemini" in (summary.get("error") or "")


def test_endpoint_ai_providers_bad_json_falls_back(isolated_jobs):
    """A malformed ai_providers value never crashes the job: it falls
    back to the env default (here: no provider -> plain extraction)."""
    from fastapi.testclient import TestClient
    from app.main import app

    with TestClient(app) as client:
        r = client.post("/api/extract",
                        data={"ai_providers": "not json{{",
                              "interactive": "false"},
                        files={"file": ("book.txt", b"hello book",
                                        "text/plain")})
        assert r.status_code == 200, r.text
        job_id = r.json()["job_id"]
        status = _wait_done(client, job_id)
        assert status["status"] == "done"


def test_endpoint_ai_test_success_and_failure(isolated_jobs, monkeypatch):
    """POST /api/ai-test always returns HTTP 200 JSON and never echoes
    the key."""
    import app.main as main_mod
    from app.ai_provider import AIProviderError
    from fastapi.testclient import TestClient
    from app.main import app

    with TestClient(app) as client:
        monkeypatch.setattr(main_mod, "complete", lambda *a, **k: "OK")
        r = client.post("/api/ai-test",
                        data={"type": "gemini", "api_key": "sk-test-xxxx",
                              "model": "gemini-3-flash-preview"})
        assert r.status_code == 200
        assert r.json() == {"ok": True, "provider": "gemini"}
        assert "sk-test-xxxx" not in r.text

        def fake_fail(*a, **k):
            raise AIProviderError("Quota exceeded for quota metric")

        monkeypatch.setattr(main_mod, "complete", fake_fail)
        r = client.post("/api/ai-test",
                        data={"type": "openrouter", "api_key": "sk-test-xxxx",
                              "model": "openai/gpt-4o-mini"})
        assert r.status_code == 200
        body = r.json()
        assert body["ok"] is False
        assert "سهمیه" in body["error"]
        assert "sk-test-xxxx" not in r.text

        # incomplete spec -> ok False, still HTTP 200
        r = client.post("/api/ai-test",
                        data={"type": "custom", "api_key": "sk-test-xxxx",
                              "model": "m"})
        assert r.status_code == 200
        assert r.json()["ok"] is False


def test_build_extract_keyless_rejected_carries_stem_and_options():
    """A keyless printed question keeps its stem + options on the
    rejected entry (2026-12-12 shinion file: 219 keyless rows
    carried nothing, so the Mini App's AI-answers rescue — built
    exactly for keyless questions — never saw them). The embedded
    «پاسخنامه» key section still answers the keyed question."""
    text = """-1 سوال کلیددار چیست؟
الف - یک
ب - دو
ج - سه
د - چهار
-2 سوال بدون کلید چیست؟
الف - پنج
ب - شش
ج - هفت
د - هشت
پاسخنامه
1-ج
"""
    out = build_exam_questions(
        _result_from_text(text),
        {"mode": "extract", "grade": "خدمات", "subject": "مراقبت و زیبایی"},
        provider=None)
    assert len(out["questions"]) == 1
    assert out["questions"][0]["correct_option"] == "C"
    assert len(out["rejected"]) == 1
    r = out["rejected"][0]
    assert r["error"] == "no answer key for this question"
    assert r["question_text"] == "سوال بدون کلید چیست؟"
    assert r["options"] == ["پنج", "شش", "هفت", "هشت"]
    assert r["source_page"] == 1

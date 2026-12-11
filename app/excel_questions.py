"""Excel question-bank import (Mini App Phase 2.3).

An admin uploads a ``.xlsx`` question bank; this module turns it into
Mini App questions. Deterministic parsing first, AI only where the
deterministic rules are not enough:

* headers — Persian or English, matched deterministically (normalized);
* correct answer — a letter (الف/ب/ج/د, A–D, 1–4), optionally with a
  «گزینه»/«option» prefix, or the full text of one of the four options;
* difficulty — deterministic token map; a cell that is empty or uses an
  unknown wording goes to ONE batched Gemini call that classifies from
  the question text only. When AI is unavailable the row keeps
  difficulty «medium» and a visible warning is recorded — never a
  silent guess, and the warning travels to the quality report;
* a row without a correct answer or without an explanation is
  REJECTED (per-row error, Excel row number), never inserted.

Every accepted row is born PENDING_REVIEW in the Mini App; this module
never activates anything. ``answer_source``/``options_source`` are
``"excel"`` so the review UI can show where the row came from.
"""

from __future__ import annotations

import io
import json
import logging
import re

from .ai_generate import parse_json_response
from .ai_provider import (AIProviderError, Provider, complete,
                          complete_with_fallback)
from .exam_questions import (
    _clean,
    _digits,
    _norm_option_letter,
    validate_miniapp_question,
)

logger = logging.getLogger(__name__)

__all__ = ["ExcelQuestionsError", "parse_excel_questions"]


def _call_ai(provider_or_list, system: str, user: str) -> str:
    """One chat call through a single Provider or a provider list
    (failover in order) — see :func:`app.exam_questions._call_ai`."""
    if isinstance(provider_or_list, list):
        text, _ = complete_with_fallback(provider_or_list, system, user)
        return text
    return complete(provider_or_list, system, user)


MAX_EXCEL_ROWS = 500  # same cap as the Worker's MAX_QUESTIONS_PER_UPLOAD

# --------------------------------------------------------------------------
# header matching (Persian + English). Headers are normalized: Arabic
# ي/ك -> Persian, ZWNJ/ZWJ -> space, extra spaces collapsed, lowercase.
# --------------------------------------------------------------------------

_AR_TO_FA = str.maketrans("يىك", "ییک")

_HEADER_GROUPS: dict[str, set[str]] = {
    "question": {
        "سوال", "سؤال", "سئوال", "پرسش", "متن سوال", "متن سؤال",
        "متن پرسش", "سوال چهارگزینه ای", "سوال چهارگزینه‌ای",
        "question", "question_text", "question text", "q",
    },
    "option_a": {
        "گزینه الف", "گزینهٔ الف", "گزینه ۱", "گزینه 1", "گزینه اول",
        "الف", "option_a", "option a", "a",
    },
    "option_b": {
        "گزینه ب", "گزینهٔ ب", "گزینه ۲", "گزینه 2", "گزینه دوم",
        "ب", "option_b", "option b", "b",
    },
    "option_c": {
        "گزینه ج", "گزینهٔ ج", "گزینه ۳", "گزینه 3", "گزینه سوم",
        "ج", "option_c", "option c", "c",
    },
    "option_d": {
        "گزینه د", "گزینهٔ د", "گزینه ۴", "گزینه 4", "گزینه چهارم",
        "د", "option_d", "option d", "d",
    },
    "correct": {
        "پاسخ صحیح", "جواب صحیح", "پاسخ درست", "جواب درست",
        "گزینه صحیح", "گزینهٔ صحیح", "کلید", "کلید پاسخ", "کلید جواب",
        "correct", "answer", "correct_option", "correct answer",
        "key", "right answer",
    },
    "explanation": {
        "توضیح تشریحی", "توضیح", "تشریحی", "دلیل", "شرح", "توضیح جواب",
        "explanation", "reason",
    },
    "chapter": {
        "فصل", "بخش", "نام فصل", "فصل/بخش", "chapter", "lesson",
        "section", "unit",
    },
    "difficulty": {
        "سختی", "سطح", "دشواری", "درجه سختی", "سطح دشواری",
        "difficulty", "level",
    },
    "grade": {"پایه", "مقطع", "grade"},
    "subject": {
        "موضوع", "رشته", "نام درس", "درس", "subject",
    },
    "source_page": {
        "صفحه", "شماره صفحه", "صفحه کتاب", "page", "source_page",
    },
}

# field -> normalized header strings (built once)
_NORM_HEADERS: dict[str, str] = {}
for _field, _names in _HEADER_GROUPS.items():
    for _name in _names:
        _NORM_HEADERS[_name] = _field


def _norm_header(cell) -> str:
    if cell is None:
        return ""
    s = str(cell).translate(_AR_TO_FA)
    s = s.replace("‌", " ").replace("‍", "")
    s = re.sub(r"\s+", " ", s).strip().lower()
    return s


_DIFFICULTY_TOKENS: dict[str, str] = {
    "آسان": "easy", "اسان": "easy", "ساده": "easy", "مقدماتی": "easy",
    "easy": "easy", "1": "easy",
    "متوسط": "medium", "معمولی": "medium", "میانی": "medium",
    "medium": "medium", "2": "medium",
    "سخت": "hard", "دشوار": "hard", "مشکل": "hard", "پیشرفته": "hard",
    "hard": "hard", "difficult": "hard", "3": "hard",
}

_DIFF_SYSTEM = (
    "تو یک دسته‌بند آموزشی هستی. سختی هر سؤال را فقط از روی متن خود "
    "سؤال حدس بزن و فقط همین آرایه JSON را برگردان:\n"
    '[{"row": 3, "difficulty": "easy"}]\n'
    "مقدار difficulty فقط یکی از این سه باشد: easy ،medium ،hard. "
    "سؤال ساده و حفظی easy است، سؤال معمولی medium است، سؤال تحلیلی یا "
    "چندمرحله‌ای hard است."
)


class ExcelQuestionsError(Exception):
    """The file cannot be read as a question bank (user-facing message)."""


def _cell_text(cell) -> str:
    """One cell as clean text (numbers/dates become plain strings)."""
    if cell is None:
        return ""
    if isinstance(cell, bool):
        return "بله" if cell else "خیر"
    if isinstance(cell, float) and cell.is_integer():
        return str(int(cell))
    return _clean(str(cell))


def _norm_difficulty(raw: str) -> str | None:
    """Deterministic difficulty mapping; None when the cell is empty or
    uses a wording we do not know (then AI classifies, see below)."""
    s = _norm_header(raw)
    if not s:
        return None
    if s in _DIFFICULTY_TOKENS:
        return _DIFFICULTY_TOKENS[s]
    for word in s.split():
        if word in _DIFFICULTY_TOKENS:
            return _DIFFICULTY_TOKENS[word]
    return None


def _parse_correct(cell, options: list[str]) -> str | None:
    """The correct answer: a letter, or the full text of one option."""
    raw = _cell_text(cell)
    if not raw:
        return None
    # "گزینه ب" / "option B" / "ب)" / "B." — strip the prefix/punct.
    s = re.sub(r"^(گزینه|option|choice)\s*[ٔ:]?\s*", "", raw.strip(),
               flags=re.IGNORECASE)
    s = s.rstrip(").:؛-").strip()
    letter = _norm_option_letter(s)
    if letter:
        return letter
    # The full text of one of the four options.
    norm_opts = [_clean(o) for o in options]
    if _clean(raw) in norm_opts:
        return "ABCD"[norm_opts.index(_clean(raw))]
    return None


def _classify_difficulty_batch(provider: Provider | list[Provider],
                               rows: list[dict]) -> dict[int, str]:
    """ONE Gemini call for rows whose difficulty cell was empty or
    unknown, classified from the question text only. ``provider`` is
    one Provider or a list of Providers (tried in order). Returns
    {excel_row_number: difficulty}. Empty when AI is unavailable or the
    reply is unusable — those rows fall back to «medium» with a visible
    warning, never a silent guess. (An all-provider failure also just
    defaults the rows: difficulty is a nice-to-have, never a reason to
    fail the whole bank.)"""
    if provider is None or not rows:
        return {}
    items = [{"row": r["row"], "question": r["question_text"]}
             for r in rows]
    prompt = ("سختی هر سؤال زیر را فقط از روی متن خود سؤال تعیین کن:\n"
              + json.dumps(items, ensure_ascii=False))
    try:
        data = parse_json_response(_call_ai(provider, _DIFF_SYSTEM, prompt))
    except AIProviderError as exc:
        logger.warning("excel difficulty classify failed: %s", exc)
        return {}
    out: dict[int, str] = {}
    if isinstance(data, list):
        for item in data:
            if not isinstance(item, dict):
                continue
            try:
                num = int(item.get("row"))
            except (TypeError, ValueError):
                continue
            diff = str(item.get("difficulty") or "").strip().lower()
            if diff in ("easy", "medium", "hard"):
                out[num] = diff
    return out


def _find_header(rows: list[tuple]) -> tuple[int, dict[int, str]] | None:
    """First row (within the first 12) that looks like a question header:
    at least 2 recognized columns, one of them the question itself."""
    for i, row in enumerate(rows[:12]):
        mapping: dict[int, str] = {}
        for j, cell in enumerate(row):
            field = _NORM_HEADERS.get(_norm_header(cell))
            if field and field not in mapping.values():
                mapping[j] = field
        if "question" in mapping.values() and len(mapping) >= 2:
            return i, mapping
    return None


def parse_excel_questions(data: bytes, filename: str,
                          defaults: dict | None = None,
                          provider: Provider | list[Provider] | None = None) -> dict:
    """Parse an .xlsx question bank into the Mini App question shape.

    ``provider`` is one Provider or a list of Providers (tried in
    order) for the difficulty-classification call.

    ``defaults``: {grade, subject, chapter} used when a column is absent
    or a cell is empty. Returns the exam-questions.json payload:
    {mode: "excel", grade, subject, chapter, source, questions,
    rejected, warnings, counts}. ``rejected`` entries carry the 1-based
    Excel row number and the reason; a row that parsed a stem + 4
    options before being rejected (e.g. no correct answer) also
    carries the parsed row data (question_text, options, chapter,
    source_page, difficulty, explanation) so the Mini App can AI-answer
    it later. ``warnings`` carry rows whose difficulty was defaulted
    (AI unavailable) or whose chapter/grade/subject fell back to the
    product defaults.
    """
    try:
        import openpyxl
    except ImportError:
        raise ExcelQuestionsError(
            "خواندن اکسل روی سرور ممکن نیست (کتابخانهٔ openpyxl نصب "
            "نشده است) — فایل را به Word یا PDF تبدیل کن.")
    defaults = defaults or {}
    grade_d = str(defaults.get("grade") or "").strip()
    subject_d = str(defaults.get("subject") or "").strip()
    chapter_d = str(defaults.get("chapter") or "").strip() or "عمومی"

    try:
        wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True,
                                    data_only=True)
    except Exception as exc:  # noqa: BLE001
        raise ExcelQuestionsError(f"فایل اکسل خوانده نشد: {exc}")
    try:
        sheet = None
        header = None
        for ws in wb.worksheets:
            rows = list(ws.iter_rows(values_only=True))
            found = _find_header(rows)
            if found:
                sheet, header = ws, found
                break
        if sheet is None or header is None:
            raise ExcelQuestionsError(
                "در هیچ برگه‌ای ردیف سرستون سؤال پیدا نشد — سرستون‌ها "
                "باید «سوال | گزینه الف/ب/ج/د | پاسخ صحیح | توضیح تشریحی» "
                "باشند (یا معادل انگلیسی آن‌ها).")
        header_row, colmap = header
        rows = list(sheet.iter_rows(values_only=True))
        # Map field -> column index (first column wins per field).
        field_col: dict[str, int] = {}
        for j, field in colmap.items():
            field_col.setdefault(field, j)

        def cell(row: tuple, field: str) -> str:
            j = field_col.get(field)
            if j is None or j >= len(row):
                return ""
            return _cell_text(row[j])

        questions: list[dict] = []
        rejected: list[dict] = []
        warnings: list[dict] = []
        need_diff: list[dict] = []
        n_data = 0
        for idx in range(header_row + 1, len(rows)):
            row = rows[idx]
            excel_row = idx + 1  # 1-based, as the user sees it
            if not row or all(c is None or str(c).strip() == ""
                             for c in row):
                continue
            n_data += 1
            if n_data > MAX_EXCEL_ROWS:
                rejected.append({"row": excel_row,
                                 "error": f"بیش از {MAX_EXCEL_ROWS} سؤال — "
                                          "فقط ۵۰۰ ردیف اول خوانده شد"})
                continue
            q_text = cell(row, "question")
            options = [cell(row, f"option_{letter}")
                       for letter in "abcd"]
            correct = _parse_correct(
                row[field_col["correct"]] if "correct" in field_col
                and field_col["correct"] < len(row) else None, options)
            explanation = cell(row, "explanation")
            grade = cell(row, "grade") or grade_d
            subject = cell(row, "subject") or subject_d
            chapter = cell(row, "chapter") or chapter_d
            source_page_raw = cell(row, "source_page")
            source_page = None
            if source_page_raw:
                try:
                    source_page = int(_digits(source_page_raw))
                except ValueError:
                    source_page = None
            diff_raw = cell(row, "difficulty")
            diff = _norm_difficulty(diff_raw)
            q = {
                "grade": grade, "subject": subject, "chapter": chapter,
                "difficulty": diff or "medium",
                "question_text": q_text,
                "option_a": options[0], "option_b": options[1],
                "option_c": options[2], "option_d": options[3],
                "correct_option": correct,
                "explanation": explanation,
                "image_url": None, "source_page": source_page,
                "answer_source": "excel", "options_source": "excel",
            }
            err = validate_miniapp_question(q)
            if err:
                entry = {"row": excel_row, "error": err}
                if q_text.strip() and len(set(options)) == 4 \
                        and all(o.strip() for o in options):
                    # The row parsed a stem + 4 options but was
                    # rejected (e.g. no correct answer): carry the
                    # parsed text so the Mini App can AI-answer it
                    # later instead of asking the user to retype it.
                    # A row rejected for a missing stem/options keeps
                    # the old two-field shape.
                    entry.update({
                        "question_text": q_text,
                        "options": options,
                        "chapter": chapter,
                        "source_page": source_page,
                        "difficulty": diff or "medium",
                        "explanation": explanation,
                    })
                rejected.append(entry)
                continue
            if diff is None:
                q["_row"] = excel_row
                need_diff.append({"row": excel_row,
                                  "question_text": q_text})
            questions.append(q)
        # One batched AI call for the rows whose difficulty was unknown.
        if need_diff:
            classified = (_classify_difficulty_batch(provider, need_diff)
                          if provider is not None else {})
            for q in questions:
                if "_row" in q:
                    got = classified.get(q["_row"])
                    if got:
                        q["difficulty"] = got
                    else:
                        warnings.append({
                            "row": q["_row"],
                            "warning": "سختی سؤال مشخص نشده بود و هوش "
                                       "مصنوعی هم در دسترس نبود — «متوسط» "
                                       "فرض شد"})
                    del q["_row"]
        # Re-validate after the difficulty fill (difficulty is always a
        # valid token by construction, so this only guards regressions).
        final: list[dict] = []
        for q in questions:
            if validate_miniapp_question(q) is None:
                final.append(q)
            else:
                rejected.append({"row": "؟",
                                 "error": "رد شد: اعتبارسنجی نهایی"})
        return {
            "mode": "excel",
            "grade": grade_d, "subject": subject_d,
            "chapter": chapter_d,
            "source": {"filename": filename, "pages": 0},
            "questions": final,
            "rejected": rejected,
            "warnings": warnings,
            "counts": {"parsed": n_data, "accepted": len(final),
                       "rejected": len(rejected)},
        }
    finally:
        try:
            wb.close()
        except Exception:  # noqa: BLE001
            pass

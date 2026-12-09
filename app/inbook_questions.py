"""In-book question detection (Mini App Phase 2.1).

A book often prints its own questions — end-of-chapter exercises
(تمرین / خودآزمایی / سؤال / پرسش / خودارزیابی / آزمون), numbered
question lists, and four-choice items — plus sometimes an answer key
(«پاسخنامه») at the back. This module finds those questions in an
already-extracted result, separates them from the prose, and turns
them into Mini App question rows:

* four-choice items printed in the book: parsed with the Phase 2
  parser (``app.exam_questions.parse_exam_text``);
* numbered open questions (no printed options): a four-choice item is
  built with AI, the correct answer grounded in the chapter text and
  the 3 distractors drawn from the same chapter's text — never
  invented facts;
* correct answer: from the book's own key when it has one (numbers
  restart per chapter, so the key is matched within the same chapter),
  otherwise derived by AI grounded strictly in the book text;
* explanation: from the book text, or an AI explanation grounded in
  the book text.

Every row records ``answer_source`` (``from-book-key`` | ``derived``)
and ``options_source`` (``printed`` | ``generated``) so the reviewer
can see where each answer came from. A question WITHOUT a correct
answer or WITHOUT an explanation is REJECTED and never inserted;
everything accepted is PENDING_REVIEW in the Mini App, never ACTIVE.

The sample book (no exercises at all) must yield 0 questions — the
detector only trusts exercise sections and printed four-choice items,
never bare numbered lists in the prose.
"""

from __future__ import annotations

import json
import logging
import re

from .ai_generate import parse_json_response
from .ai_provider import (AIProviderError, Provider, complete,
                          complete_with_fallback)
from .concepts import _is_chapter_heading, chapter_text, split_chapters
from .exam_questions import (
    _EXPL_RE,
    _KEY_HEAD_RE,
    _KEY_PAIR_RE,
    _OPT_INLINE_RE,
    _OPT_RE,
    _Q_START_RE,
    _clean,
    _digits,
    _explain_batch,
    _page_lines,
    parse_exam_text,
    parse_key_text,
    validate_miniapp_question,
)

logger = logging.getLogger(__name__)

__all__ = ["detect_inbook_questions"]


def _call_ai(provider_or_list, system: str, user: str) -> str:
    """One chat call through a single Provider or a provider list.

    A list goes through :func:`complete_with_fallback` (tries each
    provider in order); a single Provider goes through
    :func:`complete`. ``complete`` stays module-level so tests can
    stub it, as they already do."""
    if isinstance(provider_or_list, list):
        text, _ = complete_with_fallback(provider_or_list, system, user)
        return text
    return complete(provider_or_list, system, user)

_EXERCISE_WORDS = (
    "تمرین", "خودآزمایی", "خودارزیابی", "خودسنجی",
    "سؤال", "سوال", "پرسش", "آزمون",
)
_FASL_KEY_RE = re.compile(r"فصل\s+(\S+)")


def _key_pairs(line: str) -> dict[int, str]:
    """Key pairs from a line, with a leading «فصل N:» prefix stripped
    first — otherwise the chapter number itself parses as a spurious
    pair («فصل ۲: ۱-ب» would claim question 2's key is A)."""
    text = re.sub(r"^\s*فصل\s+\S+\s*[:：]?\s*", "", line)
    return parse_key_text(text)


def _is_exercise_heading(line: str) -> bool:
    """A short standalone exercise heading («تمرین»، «خودآزمایی»،
    «سؤالات فصل ۱» …). A numbered question line («سؤال ۱: …») is not
    a heading, and prose lines are far too long."""
    text = _clean(line)
    if not text or len(text.split()) > 10:
        return False
    if _Q_START_RE.match(text):
        return False
    head = text.split()[0]
    return any(head.startswith(w) or w in head for w in _EXERCISE_WORDS)


def _chapter_idx_for_page(chapters: list[dict], page_no: int) -> int:
    for i, ch in enumerate(chapters):
        if ch["start_page"] <= page_no <= ch["end_page"]:
            return i
    return 0


def _fasl_chapter_idx(chapters: list[dict], token: str) -> int | None:
    """Chapter index for a «فصل N» token (Persian/Latin digits)."""
    token = _digits(token).strip()
    for i, ch in enumerate(chapters):
        title = ch.get("title") or ""
        m = _FASL_KEY_RE.search(title)
        if m and _digits(m.group(1)).strip() == token:
            return i
    return None


def _strip_key_sections(result: dict) -> dict:
    """A copy of the result with «پاسخنامه» / key lines removed, so the
    exam parser cannot pick up the book's key as a global map (numbers
    restart per chapter — a global map would answer chapter 2's Q1
    with chapter 1's key). Key attribution is done separately, per
    chapter, by :func:`_extract_keys_by_chapter`."""
    lines_state = {"in_key": False}
    pages = []
    for page in result.get("pages", []):
        blocks = []
        for block in page.get("blocks", []):
            if block.get("type") not in ("text", "heading"):
                blocks.append(dict(block))
                continue
            kept: list[str] = []
            for ln in (block.get("text") or "").split("\n"):
                line = _clean(ln)
                if not line:
                    continue
                # A key line naming its chapter («فصل ۱: ۱-ب ۲-الف») is
                # a key line, not a chapter heading — drop it first.
                if _KEY_PAIR_RE.search(line) and (
                        lines_state["in_key"]
                        or _FASL_KEY_RE.search(line)):
                    lines_state["in_key"] = True
                    continue
                if _is_chapter_heading(line):
                    lines_state["in_key"] = False
                    kept.append(ln)
                    continue
                if _KEY_HEAD_RE.match(line):
                    lines_state["in_key"] = True
                    continue
                if lines_state["in_key"]:
                    if _Q_START_RE.match(line) and len(_clean(line)) > 8 \
                            and not _KEY_PAIR_RE.match(line):
                        lines_state["in_key"] = False
                        kept.append(ln)
                        continue
                    # A key line («۱-ب ۲-الف») or any other line inside
                    # the key section stays out.
                    continue
                kept.append(ln)
            if kept:
                new_block = dict(block)
                new_block["text"] = "\n".join(kept)
                blocks.append(new_block)
        pages.append({"page": page.get("page"), "blocks": blocks})
    out = dict(result)
    out["pages"] = pages
    return out


def _extract_keys_by_chapter(result: dict,
                             chapters: list[dict]) -> dict[int, dict[int, str]]:
    """Answer-key pairs attributed to the chapter they belong to: the
    chapter whose pages hold the key section, or the «فصل N» the key
    line names («فصل ۱: ۱-ب ۲-الف»). Returns {chapter_idx: {num: "A".."D"}}."""
    maps: dict[int, dict[int, str]] = {}
    in_key = False
    cur: int | None = None
    for page_no, raw_line in _page_lines(result):
        line = _clean(raw_line)
        if not line:
            continue
        # A key line naming its chapter is a key line, not a chapter
        # heading — attribute it before the heading reset below.
        if _FASL_KEY_RE.search(line) and _KEY_PAIR_RE.search(line):
            idx = _fasl_chapter_idx(chapters,
                                    _FASL_KEY_RE.search(line).group(1))
            if idx is not None:
                in_key = True
                cur = idx
                maps.setdefault(cur, {}).update(_key_pairs(line))
            continue
        if _is_chapter_heading(line):
            in_key = False
            cur = None
            continue
        head = _KEY_HEAD_RE.match(line)
        if head:
            in_key = True
            cur = _chapter_idx_for_page(chapters, page_no)
            rest = head.group(2) or ""
            fasl = _FASL_KEY_RE.search(rest) or _FASL_KEY_RE.search(line)
            if fasl:
                idx = _fasl_chapter_idx(chapters, fasl.group(1))
                if idx is not None:
                    cur = idx
            if cur is not None:
                maps.setdefault(cur, {}).update(_key_pairs(rest))
            continue
        if not in_key:
            continue
        if _Q_START_RE.match(line) and len(line) > 8 \
                and not _KEY_PAIR_RE.match(line):
            in_key = False
            cur = None
            continue
        pairs = _key_pairs(line)
        if pairs and cur is not None:
            maps.setdefault(cur, {}).update(pairs)
    return maps


def _find_exercise_zones(result: dict,
                         chapters: list[dict]) -> list[dict]:
    """Exercise sections: {chapter_idx, start_page, end_page}.

    A zone opens at an exercise heading and runs to the next chapter
    heading (or the end of the book). Zones are the only place open
    (option-less) numbered questions are trusted."""
    stripped = _strip_key_sections(result)
    zones: list[dict] = []
    cur: dict | None = None
    for page_no, raw_line in _page_lines(stripped):
        line = _clean(raw_line)
        if not line:
            continue
        if _is_chapter_heading(line) or _KEY_HEAD_RE.match(line):
            cur = None
            continue
        if _is_exercise_heading(line):
            if cur is not None:
                cur["end_page"] = page_no
            cur = {"chapter_idx": _chapter_idx_for_page(chapters, page_no),
                   "start_page": page_no, "end_page": page_no}
            zones.append(cur)
            continue
        if cur is not None:
            cur["end_page"] = page_no
    return zones


def _parse_open_questions(result: dict, zone: dict) -> list[dict]:
    """Numbered questions inside one exercise zone that carry no printed
    options (``parse_exam_text`` rejects those). Items that do carry
    option lines are left to the four-choice parser."""
    stripped = _strip_key_sections(result)
    items: list[dict] = []
    cur: dict | None = None
    # Lines before the exercise heading (the chapter heading, the
    # chapter prose) are not questions — wait for the heading first.
    seen_heading = False

    def flush():
        nonlocal cur
        if cur is not None and not cur["has_options"] \
                and len(cur["stem"]) >= 3:
            items.append(cur)
        cur = None

    for page_no, raw_line in _page_lines(stripped):
        if not (zone["start_page"] <= page_no <= zone["end_page"]):
            continue
        line = _clean(raw_line)
        if not line:
            continue
        if not seen_heading:
            if _is_exercise_heading(line):
                seen_heading = True
            continue
        # A key section ends the questions: nothing after it in this
        # zone is a question (and key lines must never join a stem).
        if _is_chapter_heading(line) or _KEY_HEAD_RE.match(line) \
                or (_FASL_KEY_RE.search(line)
                    and _KEY_PAIR_RE.search(line)):
            flush()
            break
        m = _Q_START_RE.match(line)
        if m:
            try:
                num = int(_digits(m.group(2)))
            except ValueError:
                continue
            stem = _clean(m.group(3))
            if m.group(1):
                stem = (m.group(1) + " " + stem).strip()
            if len(stem) < 3:
                continue
            flush()
            cur = {"number": num, "stem": stem, "source_page": page_no,
                   "has_options": False}
            continue
        if cur is None:
            continue
        if _OPT_RE.match(line) or len(_OPT_INLINE_RE.findall(line)) >= 2:
            cur["has_options"] = True
            continue
        if _EXPL_RE.match(line):
            continue
        cur["stem"] += " " + line
    flush()
    return items


def _chapter_mini_result(result: dict, chapter: dict,
                         drop_spans: list[tuple[int, int]]) -> dict:
    """A chapter's lines as a mini result for the four-choice parser,
    with the open-question lines removed.

    A numbered open question followed by a four-choice question would
    otherwise eat the next question's number as an option (digit-led
    lines match the option pattern) — removing the open items' lines
    first leaves the parser only the printed four-choice items.
    ``drop_spans`` are (start_idx, end_idx) over the chapter's flat
    lines, end-exclusive."""
    lines = [(p, ln) for (p, ln) in _page_lines(result)
             if chapter["start_page"] <= p <= chapter["end_page"]]
    kept = [(p, ln) for i, (p, ln) in enumerate(lines)
            if not any(s <= i < e for s, e in drop_spans)]
    by_page: dict[int, list[str]] = {}
    for page_no, ln in kept:
        by_page.setdefault(page_no, []).append(ln)
    pages = []
    for page_no in sorted(by_page):
        text = "\n".join(by_page[page_no])
        if text.strip():
            pages.append({"page": page_no,
                          "blocks": [{"type": "text", "text": text,
                                      "page": page_no}]})
    if not pages:
        pages = [{"page": chapter["start_page"], "blocks": []}]
    return {"filename": result.get("filename") or "",
            "pages": pages, "images": result.get("images", [])}


def _open_item_spans(lines: list[tuple[int, str]],
                     items: list[dict]) -> list[tuple[int, int]]:
    """Line spans of the open items (stem + continuations, up to the
    next numbered line, chapter heading or key section)."""
    spans: list[tuple[int, int]] = []
    used: set[int] = set()
    for item in items:
        start = None
        for i, (page_no, raw_line) in enumerate(lines):
            if i in used or page_no != item["source_page"]:
                continue
            line = _clean(raw_line)
            m = _Q_START_RE.match(line)
            if not m:
                continue
            try:
                num = int(_digits(m.group(2)))
            except ValueError:
                continue
            if num == item["number"] and item["stem"][:20] in line:
                start = i
                break
        if start is None:
            continue
        end = len(lines)
        for j in range(start + 1, len(lines)):
            ln = _clean(lines[j][1])
            if _Q_START_RE.match(ln) or _is_chapter_heading(ln) \
                    or _KEY_HEAD_RE.match(ln):
                end = j
                break
        spans.append((start, end))
        used.add(start)
    return spans


# --------------------------------------------------------------------------
# AI: derive an answer / build an MCQ, grounded in the chapter text
# --------------------------------------------------------------------------

_DERIVE_SYSTEM = (
    "شما معلم هستید و فقط یک شیء JSON معتبر برمی‌گردانید."
)
_BUILD_SYSTEM = (
    "شما طراح حرفه‌ای سؤال چهارگزینه‌ای آموزشی به زبان فارسی هستید و فقط "
    "یک شیء JSON معتبر برمی‌گردانید."
)


def _derive_correct(provider: Provider | list[Provider] | None,
                    row: dict,
                    chapter_excerpt: str) -> dict | None:
    """Which printed option is correct, from the chapter text only.

    Returns {"correct_option", "explanation"} or None when the text
    does not determine the answer (the row is then rejected, never
    guessed). When every provider in a list fails, the all-fail error
    is re-raised (the job must fail with the Persian reason)."""
    if provider is None:
        return None
    opts = "\n".join(
        f"{letter}. {row['option_' + letter.lower()]}"
        for letter in ("A", "B", "C", "D"))
    prompt = (
        "سؤال زیر با ۴ گزینه از یک کتاب آموزشی آمده است. فقط با متن همان "
        "فصل که پایین می‌آید، بگو کدام گزینه درست است و در ۱ تا ۲ جملهٔ "
        "فارسی توضیح بده چرا. اگر متن فصل جواب را مشخص نمی‌کند، "
        '"correct_option": null بگذار و توضیح را خالی بگذار.\n'
        "فقط همین شیء JSON را برگردان:\n"
        '{"correct_option": "A"|"B"|"C"|"D"|null, "explanation": "..."}\n\n'
        f"سؤال: {row['question_text']}\n{opts}\n\n"
        "متن فصل:\n" + chapter_excerpt
    )
    try:
        data = parse_json_response(_call_ai(provider, _DERIVE_SYSTEM, prompt))
    except (AIProviderError, ValueError, TypeError) as exc:
        if isinstance(exc, AIProviderError) \
                and getattr(exc, "all_failed", False):
            raise
        logger.warning("derive answer failed: %s", exc)
        return None
    if not isinstance(data, dict):
        return None
    letter = (data.get("correct_option") or "").strip().upper()
    expl = str(data.get("explanation") or "").strip()
    if letter not in ("A", "B", "C", "D") or not expl:
        return None
    return {"correct_option": letter, "explanation": expl}


def _build_mcq(provider: Provider | list[Provider] | None, stem: str,
               chapter_excerpt: str) -> dict | None:
    """Turn an open question into a four-choice item: the correct answer
    is stated in the chapter text, the 3 distractors are drawn from the
    same chapter's text. Returns the model row or None. When every
    provider in a list fails, the all-fail error is re-raised (the job
    must fail with the Persian reason)."""
    if provider is None:
        return None
    prompt = (
        "سؤال باز زیر از تمرین‌های یک کتاب آموزشی است. از متن همان فصل، "
        "یک سؤال چهارگزینه‌ای بساز: جواب درست دقیقاً همان چیزی باشد که "
        "در متن آمده، و ۳ گزینهٔ نادرست هم از مطالب همان فصل برداشته "
        "شوند — هیچ مطلبی از بیرون متن اضافه نکن. در ۱ تا ۲ جملهٔ فارسی "
        "هم توضیح بده چرا گزینهٔ درست، درست است. اگر متن فصل جواب را "
        "نمی‌دهد، آرایهٔ گزینه‌ها را خالی بگذار.\n"
        "فقط همین شیء JSON را برگردان:\n"
        '{"options": ["...", "...", "...", "..."], '
        '"correct_option": "A"|"B"|"C"|"D", "explanation": "..."}\n\n'
        f"سؤال: {stem}\n\nمتن فصل:\n" + chapter_excerpt
    )
    try:
        data = parse_json_response(_call_ai(provider, _BUILD_SYSTEM, prompt))
    except (AIProviderError, ValueError, TypeError) as exc:
        if isinstance(exc, AIProviderError) \
                and getattr(exc, "all_failed", False):
            raise
        logger.warning("build MCQ failed: %s", exc)
        return None
    if not isinstance(data, dict):
        return None
    opts = data.get("options")
    if not isinstance(opts, list) or len(opts) != 4:
        return None
    opts = [re.sub(r"\s+", " ", str(o or "")).strip() for o in opts]
    letter = (data.get("correct_option") or "").strip().upper()
    expl = str(data.get("explanation") or "").strip()
    if len(set(opts)) != 4 or any(not o for o in opts):
        return None
    if letter not in ("A", "B", "C", "D") or not expl:
        return None
    return {"options": opts, "correct_option": letter, "explanation": expl}


# --------------------------------------------------------------------------
# orchestrator
# --------------------------------------------------------------------------

def detect_inbook_questions(result: dict, grade: str, subject: str,
                            provider: Provider | list[Provider] | None = None) -> dict:
    """Detect the questions printed inside an extracted book.

    ``provider`` is one Provider or a list of Providers (tried in
    order). Returns the Mini App payload shape (mode "inbook"):
    questions with grade/subject/chapter/difficulty/correct_option/
    explanation/image_url/source_page plus answer_source +
    options_source, rejected rows with numbers + reasons, and counts.
    Raises AIProviderError / ExamQuestionsError when every provider in
    a list fails, carrying the Persian all-fail reason.
    """
    grade = (grade or "").strip()
    subject = (subject or "").strip()
    chapters = split_chapters(result)
    if not chapters:
        chapters = [{"index": 1, "title": "عمومی",
                     "start_page": 1, "end_page": 10 ** 9,
                     "printed_page": None}]
    pages = result.get("pages", []) or []
    if not grade or not subject:
        raise ValueError("grade and subject are required")

    zones = _find_exercise_zones(result, chapters)
    key_maps = _extract_keys_by_chapter(result, chapters)
    stripped = _strip_key_sections(result)
    # Open questions first (per zone): their lines are removed from the
    # four-choice parse so they cannot eat the next question's number.
    open_by_chapter: dict[int, list[dict]] = {}
    for zone in zones:
        for item in _parse_open_questions(result, zone):
            open_by_chapter.setdefault(zone["chapter_idx"], []).append(item)
    # Four-choice items, parsed per chapter (a chapter boundary resets
    # the parser, so an open question can never swallow the next
    # chapter's first question).
    rows: list[dict] = []
    parse_rejected: list[dict] = []
    for ch_idx, chapter in enumerate(chapters):
        lines = [(p, ln) for (p, ln) in _page_lines(stripped)
                 if chapter["start_page"] <= p <= chapter["end_page"]]
        spans = _open_item_spans(lines, open_by_chapter.get(ch_idx, []))
        mini = _chapter_mini_result(stripped, chapter, spans)
        ch_rows, ch_rej = parse_exam_text(mini, key={})
        for r in ch_rows:
            r["_chapter_idx"] = ch_idx
        rows.extend(ch_rows)
        parse_rejected.extend(ch_rej)

    def excerpt(chapter: dict) -> str:
        try:
            text = chapter_text(result, chapter)
        except Exception:  # noqa: BLE001
            text = ""
        return text[:6000]

    questions: list[dict] = []
    rejected: list[dict] = []
    seen_stems: set[str] = set()

    # --- four-choice items printed in the book (anywhere) ---
    need_expl: list[dict] = []
    for row in rows:
        ch_idx = row.get("_chapter_idx", 0)
        chapter = chapters[ch_idx]
        correct = key_maps.get(ch_idx, {}).get(row["number"])
        answer_source = "from-book-key" if correct else None
        if not correct:
            derived = _derive_correct(provider, row, excerpt(chapter))
            if derived is None:
                rejected.append({
                    "number": row["number"],
                    "chapter": chapter["title"],
                    "error": "no answer key in the book for this question "
                             "and no AI answer could be derived from the "
                             "book text",
                    "source_page": row.get("source_page")})
                continue
            correct = derived["correct_option"]
            answer_source = "derived"
            if not row.get("explanation"):
                row["explanation"] = derived["explanation"]
        q = {
            "grade": grade, "subject": subject,
            "chapter": chapter["title"],
            "difficulty": "medium",
            "question_text": row["question_text"],
            "option_a": row["option_a"], "option_b": row["option_b"],
            "option_c": row["option_c"], "option_d": row["option_d"],
            "correct_option": correct,
            "explanation": (row.get("explanation") or "").strip(),
            "image_url": ("images/" + row["image_name"])
                         if row.get("image_name") else None,
            "source_page": row["source_page"],
            "answer_source": answer_source,
            "options_source": "printed",
        }
        err = validate_miniapp_question(q)
        if err:
            rejected.append({"number": row["number"],
                             "chapter": chapter["title"],
                             "error": err,
                             "source_page": row.get("source_page")})
            continue
        if not q["explanation"]:
            need_expl.append(q)
            continue
        norm = re.sub(r"\s+", " ", q["question_text"]).strip()
        if norm in seen_stems:
            continue
        seen_stems.add(norm)
        questions.append(q)

    # Explanations for key-answered rows that have none: one AI batch,
    # grounded in the questions themselves (book text); without AI the
    # rows are rejected, never guessed.
    if need_expl:
        expl_map: dict[int, str] = {}
        if provider is not None:
            batch = [{
                "number": i + 1, "question_text": q["question_text"],
                "option_a": q["option_a"], "option_b": q["option_b"],
                "option_c": q["option_c"], "option_d": q["option_d"],
                "correct_option": q["correct_option"],
            } for i, q in enumerate(need_expl)]
            expl_map = _explain_batch(provider, batch)
        for i, q in enumerate(need_expl):
            expl = expl_map.get(i + 1, "")
            if not expl:
                rejected.append({
                    "number": None, "chapter": q["chapter"],
                    "error": "no explanation (source has none and AI "
                             "could not write one)",
                    "source_page": q.get("source_page")})
                continue
            q["explanation"] = expl
            norm = re.sub(r"\s+", " ", q["question_text"]).strip()
            if norm in seen_stems:
                continue
            seen_stems.add(norm)
            questions.append(q)

    # --- open numbered questions inside exercise zones ---
    open_numbers: set[tuple[int, int]] = set()
    for ch_idx, items in open_by_chapter.items():
        chapter = chapters[ch_idx]
        for item in items:
            open_numbers.add((ch_idx, item["number"]))
            built = _build_mcq(provider, item["stem"], excerpt(chapter))
            if built is None:
                rejected.append({
                    "number": item["number"],
                    "chapter": chapter["title"],
                    "error": "open question: no AI provider (or the "
                             "chapter text does not determine an answer) "
                             "to build choices from the book text",
                    "source_page": item["source_page"]})
                continue
            opts = built["options"]
            q = {
                "grade": grade, "subject": subject,
                "chapter": chapter["title"],
                "difficulty": "medium",
                "question_text": item["stem"],
                "option_a": opts[0], "option_b": opts[1],
                "option_c": opts[2], "option_d": opts[3],
                "correct_option": built["correct_option"],
                "explanation": built["explanation"],
                "image_url": None,
                "source_page": item["source_page"],
                "answer_source": "derived",
                "options_source": "generated",
            }
            err = validate_miniapp_question(q)
            if err:
                rejected.append({"number": item["number"],
                                 "chapter": chapter["title"],
                                 "error": err,
                                 "source_page": item["source_page"]})
                continue
            norm = re.sub(r"\s+", " ", q["question_text"]).strip()
            if norm in seen_stems:
                continue
            seen_stems.add(norm)
            questions.append(q)

    # The parser's own rejects for open items we already handled (or
    # rejected above) would double-count them — drop those entries.
    for entry in parse_rejected:
        page_no = entry.get("source_page")
        num = entry.get("number")
        if page_no is not None and num is not None:
            ch_idx = _chapter_idx_for_page(chapters, page_no)
            if (ch_idx, num) in open_numbers:
                continue
        rejected.append({
            "number": entry.get("number"),
            "error": entry.get("error", "rejected"),
            "source_page": page_no,
        })

    return {
        "mode": "inbook",
        "grade": grade, "subject": subject, "chapter": "",
        "source": {"filename": result.get("filename") or "",
                   "pages": len(pages)},
        "questions": questions,
        "rejected": rejected,
        "counts": {"parsed": len(questions) + len(rejected),
                   "accepted": len(questions),
                   "rejected": len(rejected)},
    }

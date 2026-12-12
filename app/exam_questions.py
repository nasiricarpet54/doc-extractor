"""Exam-question production for the Ziba-Amooz Mini App (Phase 2).

Two input paths, one output shape (the Mini App ``questions`` rows):

* ``extract`` — already-designed questions supplied as PDF / Word / text /
  image: parse the numbered questions + 4 options deterministically, take
  the correct answer ONLY from an answer key (embedded «پاسخنامه» section
  or a separately supplied key file/text), and generate the explanatory
  answer with AI when the source has none — but only as a best effort:
  unnumbered questions (a bare stem followed by an «الف)» option line),
  bare-option questions (stem + 4 plain lines, inside «سوالات شایستگی»
  sections only), and bare-letter/digit keys (one entry per line, in
  question order, scoped to their section) are parsed the same way;
  «سوالات شایستگی N <title>» headings set the chapter and
  «سوالات/سطح آسان|متوسط|سخت|دشوار» headings set the difficulty.
  extracting printed questions is deterministic parsing and does NOT
  need AI. When every provider fails (or none is configured) the rows
  are still accepted with an empty explanation and the job finishes
  ``done`` (``counts.without_explanation`` says how many). A row
  without a correct answer is REJECTED, never inserted.
* ``generate`` — from the book's own extracted text: chunk the text
  (~2800 chars, 300 overlap, per chapter) and ask Gemini for 8 MCQs per
  batch, following the Apps Script QuestionGenerator v5 rules: only from
  the given text, return [] for an unrelated chunk, text-only questions
  (no AI images), every question with correct option + explanation,
  difficulty mix 40% easy / 40% medium / 20% hard (TVTO spec). AI is
  the point of generation, so explanations stay strictly required
  there: an all-provider failure raises the Persian all-fail reason
  and the job fails.

Grounding rules (user standing rules, non-negotiable):
* questions come ONLY from the source text — never invented facts;
* math questions only from the book itself, with correct answers;
* image questions use ONLY the book's own extracted images, never
  AI-generated ones; every image question is born PENDING_REVIEW.
* everything produced here lands PENDING_REVIEW in the Mini App; this
  module never activates anything.

Output shape (``exam-questions.json``)::

    {"mode": "generate"|"extract", "grade": ..., "subject": ...,
     "chapter": ..., "source": {"filename": ..., "job_id": ...,
     "source_job_id": ...|null, "pages": N},
     "questions": [{grade, subject, chapter, difficulty,
       question_text, option_a, option_b, option_c, option_d,
       correct_option, explanation, image_url, source_page}],
     "rejected": [{"number": ..., "error": ...}],
     "descriptive": [{number, question_text, chapter, difficulty,
       source_page}] (mode == "extract" only: descriptive questions
       printed without options — see parse_descriptive_text; the Mini
       App stages them and designs four-choice questions from them
       with AI, never inserting them as-is),
     "counts": {"parsed": N, "accepted": M, "rejected": K,
                "without_explanation": W, "descriptive": D,
                "hidden_keys": H, "underline_keys": U,
                "bold_keys": B, "color_keys": C,
                "hidden_key_ambiguous": A,
                "underline_ambiguous": A}}

Hidden keys: a keyless row whose correct option is underlined,
bold, or differently colored in the source PDF (spec
``_source_pdf_path``, set by main.py from the job's input.pdf) is
filled from that signal and carries ``answer_source`` =
``"underlined"`` | ``"bold"`` | ``"colored"`` (strongest agreeing
signal, in that order; None for a printed key). Signals are judged
on the four sibling options only, fail-closed: conflicting or
multiple standouts stay keyless and count as
``hidden_key_ambiguous``. A printed key always wins — hidden
signals never overwrite one. See app/hidden_keys.py.

``without_explanation`` counts accepted rows whose ``explanation`` is
empty — only ``mode == "extract"`` can produce those (best-effort AI);
``mode == "generate"`` always reports 0. The Mini App Worker picks its
import validation from ``mode``: extract rows may carry an empty
explanation, generate rows may not.

``image_url`` carries the Doc Extractor image path (``images/<name>``)
when a question is tied to a real book image; the Mini App copies that
image into its own R2 and rewrites the field. Generated questions always
have ``image_url`` null.
"""

from __future__ import annotations

import json
import logging
import re
from pathlib import Path

from .ai_generate import parse_json_response
from .ai_provider import (AIProviderError, Provider, complete,
                          complete_any, complete_with_fallback)
from .concepts import _is_chapter_heading, split_chapters
from .hidden_keys import HiddenKeyAnalyzer, apply_hidden_keys, option_markers

logger = logging.getLogger(__name__)

__all__ = [
    "ExamQuestionsError",
    "build_exam_questions",
    "descriptive_to_mcq",
    "parse_descriptive_text",
    "parse_exam_text",
    "parse_key_text",
    "validate_miniapp_question",
    "wrap_image_to_pdf",
]

MCQ_PER_BATCH = 8
MAX_BATCHES = 5            # at most 5 Gemini batches per job (<=40 questions)
MAX_QUESTIONS = 40
CHUNK_SIZE = 2800
CHUNK_OVERLAP = 300

_DIFFICULTIES = ("easy", "medium", "hard")
_DIFF_FROM_MODEL = {"EASY": "easy", "MEDIUM": "medium", "HARD": "hard"}

# Persian / Arabic / Latin digits -> Latin.
_DIGIT_MAP = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")
_BIDI = "".join(chr(c) for c in list(range(0x202A, 0x202F)) + list(range(0x2066, 0x206A)) + [0x200E, 0x200F, 0xFEFF])
_OPTION_LETTERS = {"الف": "A", "ب": "B", "ج": "C", "د": "D",
                   "1": "A", "2": "B", "3": "C", "4": "D",
                   "A": "A", "B": "B", "C": "C", "D": "D"}
_IMAGE_WORDS = ("شکل", "تصویر", "نقشه", "جدول", "عکس", "نمودار")


class ExamQuestionsError(Exception):
    """The question step cannot run (user-facing message)."""


# --------------------------------------------------------------------------
# text helpers
# --------------------------------------------------------------------------

def _clean(text: str) -> str:
    """Collapse bidi controls + whitespace (keeps the wording).

    Bidi marks in PDF text are often the only boundary between a number
    and the following word (``-1\\u202cمنظور``), so they become a space
    instead of vanishing — otherwise ``-1منظور`` would never match the
    question-number pattern.
    """
    if not text:
        return ""
    out = text
    for ch in _BIDI:
        out = out.replace(ch, " ")
    return re.sub(r"\s+", " ", out).strip()


def _digits(text: str) -> str:
    return (text or "").translate(_DIGIT_MAP)


def _norm_option_letter(raw: str) -> str | None:
    return _OPTION_LETTERS.get(_clean(raw).replace(" ", "").upper())


def validate_miniapp_question(q: dict,
                              require_explanation: bool = True) -> str | None:
    """Mirror of the Mini App's validateQuestionRow + explanation rule.

    Returns an error string, or None when the row is insertable. Every
    question must have a correct answer; an explanation is required by
    default (``mode == "generate"`` and the in-book path). Pass
    ``require_explanation=False`` for ``mode == "extract"`` rows:
    extracting printed questions is deterministic parsing, the
    explanation is best-effort AI, and a row without one is still
    insertable (the Mini App picks this validation from the payload's
    ``mode``).
    """
    if not q or not isinstance(q, dict):
        return "row is not an object"
    for f in ("grade", "subject", "chapter", "question_text",
              "option_a", "option_b", "option_c", "option_d"):
        if not q.get(f) or not isinstance(q[f], str) or not q[f].strip():
            return f"{f} is required"
    if q.get("difficulty") not in _DIFFICULTIES:
        return "difficulty must be easy, medium or hard"
    if q.get("correct_option") not in ("A", "B", "C", "D"):
        return "correct_option must be A, B, C or D"
    if require_explanation and (not q.get("explanation")
                                or not str(q["explanation"]).strip()):
        return "explanation is required"
    opts = [q["option_a"].strip(), q["option_b"].strip(),
            q["option_c"].strip(), q["option_d"].strip()]
    if len(set(opts)) != 4:
        return "options must be 4 distinct non-empty strings"
    if q.get("source_page") is not None and not isinstance(q["source_page"], int):
        return "source_page must be an integer"
    return None


# --------------------------------------------------------------------------
# answer-key parsing
# --------------------------------------------------------------------------

_KEY_HEAD_RE = re.compile(
    r"^\s*(پاسخنامه|پاسخ‌نامه|کلید\s*(سؤالات|سوالات|پاسخ‌ها)?|جواب[‌\s]*های\s*درست)\s*[:：\-]?\s*(.*)$")
_KEY_PAIR_RE = re.compile(
    r"([0-9۰-۹٠-٩]+)\s*[-–—:.)\s]+\s*(الف|ب|ج|د|[A-Da-d]|[1-4۱-۴])(?![آ-یa-zA-Z])")


def parse_key_text(text: str) -> dict[int, str]:
    """Parse an answer key from free text or a JSON map.

    Accepted: JSON like ``{"1": "ب"}`` / ``{"1": "B"}``; or pairs like
    ``1-ب`` ``۲: الف`` ``3. C`` one per line or space separated.
    Returns {question_number: "A"|"B"|"C"|"D"}.
    """
    if not text or not str(text).strip():
        return {}
    raw = str(text).strip()
    if raw.startswith("{"):
        try:
            data = json.loads(raw)
            out = {}
            for k, v in (data or {}).items():
                try:
                    num = int(_digits(str(k)))
                except ValueError:
                    continue
                letter = _norm_option_letter(str(v))
                if letter:
                    out[num] = letter
            return out
        except (json.JSONDecodeError, ValueError, AttributeError):
            pass
    out = {}
    for m in _KEY_PAIR_RE.finditer(raw):
        try:
            num = int(_digits(m.group(1)))
        except ValueError:
            continue
        letter = _norm_option_letter(m.group(2))
        if letter:
            out[num] = letter
    return out


# --------------------------------------------------------------------------
# deterministic exam parsing (mode=extract)
# --------------------------------------------------------------------------

_Q_START_RE = re.compile(
    r"^\s*(?:([A-Za-z]{1,6})\s+[-–—]\s*)?[-–—]?\s*([0-9۰-۹٠-٩]+)\s*[\.\)\-ـ]?\s+(.+)$")
# A question number on its own line ("451" then "-" then "PH" then the
# stem) — the real exam PDF lays some questions out this way.
_BARE_NUM_RE = re.compile(r"^\s*[-–—]?\s*([0-9۰-۹٠-٩]+)\s*[-–—]?\s*$")
_PUNCT_ONLY_RE = re.compile(r"^[\s\-–—ـ\.\)\(:؛,]+$")
_OPT_RE = re.compile(
    r"^\s*(الف|ب|ج|د|[1-4۱-۴]|[A-Da-d])(?=[\s\-–—\.\)\(\u0640:]|$)\s*(.+)$")
_OPT_INLINE_RE = re.compile(
    r"(?<![^\s])(الف|ب|ج|د|[A-Da-d])\s*[\.\)\(\-:ـ]\s*")
# Tourism-book layout (deterministic, no AI): competency sections,
# difficulty sub-headings, bare-letter keys, bare options.
_COMPETENCY_RE = re.compile(
    r"^\s*سوالات\s*شایستگی\s*([0-9۰-۹٠-٩]+)\s*(.*)$")
_DIFF_HEADING_RE = re.compile(
    r"^\s*(?:سوالات|سطح)\s+(آسان|متوسط|سخت|دشوار)\s*(?:\([^)]*\))?\s*[:：]?\s*$")
_DIFF_MAP = {"آسان": "easy", "متوسط": "medium", "سخت": "hard",
            "دشوار": "hard"}
_PAGE_MARK_RE = re.compile(
    r"^\s*---+\s*صفحه[ٔه]?\s*[0-9۰-۹٠-٩]+\s*---+\s*$")
# One bare key entry on its own line: a Persian / Latin letter or a
# digit 1-4, with an optional trailing separator.
_BARE_KEY_RE = re.compile(
    r"^\s*(الف|ب|ج|د|[1-4۱-۴]|[A-Da-d])\s*[\.\)\u0640:]?\s*$")
def _option_text(rest: str) -> str:
    """The dash after the option letter is a visual separator and the
    content can sit on either side of it: ``الف RF -`` means "RF",
    ``الف PH - قلیایی قوی`` means "PH قلیایی قوی", ``الف 3 - الیه``
    means "3 الیه". Join both sides of the first dash. The separator
    itself is stripped first: ``الف) تهران`` means "تهران" (the
    paren/dot/colon form leaves a leading ")" in the option otherwise
    — the tourism book writes every option that way)."""
    rest = re.sub(r"^[\s\.\)\(\:\-–—ـ]+", "", rest or "")
    parts = re.split(r"[\-–—ـ]", rest, maxsplit=1)
    if len(parts) == 2:
        return _clean(parts[0] + " " + parts[1])
    return _clean(rest)


_EXPL_RE = re.compile(r"^(توضیح|پاسخ\s*تشریحی|علت|دلیل)\s*[:：]?\s*(.+)$")


def _page_lines(result: dict) -> list[tuple[int, str]]:
    """Flatten extracted pages into (page_no, line) pairs, in order."""
    lines: list[tuple[int, str]] = []
    for page in result.get("pages", []):
        page_no = page.get("page")
        for block in page.get("blocks", []):
            if block.get("type") not in ("text", "heading", "table"):
                continue
            if block.get("type") == "table":
                for row in block.get("rows") or []:
                    lines.append((page_no, " | ".join(row)))
                continue
            for ln in (block.get("text") or "").split("\n"):
                if ln.strip():
                    lines.append((page_no, ln))
    return lines


def _page_line_meta(result: dict) -> list[dict | None]:
    """Per-line geometry/style, parallel to :func:`_page_lines`.

    Hidden-key signals are judged from each option's line box/style
    (app/hidden_keys.py), so the flattened lines need their geometry:
    page, bbox, style, and — on visual-line blocks from
    :mod:`app.hidden_keys` — the per-option segments. A block's
    ``lines`` entries pair with its text lines by index when the
    counts agree; otherwise the block bbox/style is the (coarser)
    fallback. The flattening mirrors ``_page_lines`` exactly, so
    index i here is line i there (the ``_option_refs`` indices)."""
    meta: list[dict | None] = []
    for page in result.get("pages", []):
        pg = page.get("page")
        for block in page.get("blocks", []):
            bt = block.get("type")
            if bt not in ("text", "heading", "table"):
                continue
            if bt == "table":
                for _row in block.get("rows") or []:
                    meta.append(None)
                continue
            text_lines = (block.get("text") or "").split("\n")
            block_lines = block.get("lines") or []
            paired = block_lines if len(block_lines) == len(
                text_lines) else []
            for i, ln in enumerate(text_lines):
                if not ln.strip():
                    continue
                entry = paired[i] if i < len(paired) else {}
                m = {"page": pg,
                     "bbox": entry.get("bbox") or block.get("bbox"),
                     "style": entry.get("style")
                     or block.get("style") or {}}
                if len(text_lines) == 1 and block.get("segments"):
                    m["segments"] = block["segments"]
                meta.append(m)
    return meta


def parse_exam_text(result: dict, key: dict[int, str] | None = None) -> tuple[list[dict], list[dict]]:
    """Parse already-designed questions out of extracted pages.

    Layouts (all deterministic, no AI)::

        numbered (the real Ziba-Amooz exam files):
            -1 <stem...>
            الف - <option>   ب - <option>   ج - <option>   د - <option>
        unnumbered (tourism book): a bare stem line whose next
        non-empty line is an «الف)» option line; options on separate
        lines. A third layout has bare options — stem + 4 plain lines
        with no markers — recognised only inside a «سوالات شایستگی»
        section, where the strict stem + 4 plain lines grouping is
        unambiguous. A «پاسخنامه» section is read as the key: it may
        list bare option letters/digits (one per line, in question
        order) instead of «1-ب» pairs. «سوالات شایستگی N <title>»
        headings set the chapter and «سوالات/سطح آسان|متوسط|سخت|دشوار»
        headings set the difficulty of the questions that follow.

    Section scoping: a «سوالات شایستگی» heading remembers
    ``section_base`` (how many questions were parsed before it). Bare
    key entries map positionally onto that section's questions
    (``section_base + position``); numbered key pairs map the same way
    when the section's questions are unnumbered, and by their printed
    number when the section's questions are numbered (today's global
    behaviour — the 818-question exam has a single key section and no
    competency headings, so base is 0 and nothing changes there).
    A key section runs to the next competency heading or the end of
    the text: what follows a key is the next section (or trailing
    project text, which is swallowed, never parsed as questions).

    Returns (parsed_rows, rejected) where a parsed row still needs a
    correct answer + explanation before it can be inserted; rows with
    fewer than 4 options are rejected here. Rows carry ``difficulty``
    (only when a difficulty heading was seen) and ``chapter`` (only
    when a competency heading was seen); ``build_exam_questions``
    falls back to the spec values otherwise.
    """
    key = dict(key or {})
    lines = _page_lines(result)
    images_by_page: dict[int, list[str]] = {}
    for img in result.get("images", []) or []:
        images_by_page.setdefault(img.get("page"), []).append(img.get("filename") or img.get("id", ""))
    rows: list[dict] = []
    rejected: list[dict] = []
    cur: dict | None = None
    last_num = 0
    # --- section state (tourism-book layout) ---
    in_section = False          # inside a «سوالات شایستگی» section
    section_base = 0            # rows parsed before the current section
    section_numbered = False    # this section's questions carry printed numbers
    cur_chapter: str | None = None
    cur_difficulty: str | None = None
    bare_mode = False           # current question's options are bare lines
    in_key_section = False
    key_base = 0
    key_pos = 0

    def flush():
        nonlocal cur, bare_mode
        if cur is None:
            return
        opts = cur["options"]
        cur["question_text"] = cur["question_text"].strip()
        if not cur["question_text"]:
            rejected.append({"number": cur["number"], "error": "empty stem",
                             "source_page": cur["source_page"]})
        elif len(opts) < 4:
            rejected.append({"number": cur["number"],
                             "error": f"only {len(opts)} option(s) found",
                             "source_page": cur["source_page"]})
        else:
            cur["option_a"], cur["option_b"], cur["option_c"], cur["option_d"] = (
                opts[0], opts[1], opts[2], opts[3])
            rows.append(cur)
        cur = None
        bare_mode = False

    def _next_idx(i: int) -> int | None:
        """Index of the next non-empty, non-page-marker line at/after i."""
        while i < len(lines):
            ln = _clean(lines[i][1])
            if ln and not _PAGE_MARK_RE.match(ln):
                return i
            i += 1
        return None

    def _is_plain(ln: str) -> bool:
        """A content line that is not a heading, option, key or number."""
        if not ln or _PAGE_MARK_RE.match(ln):
            return False
        if (_COMPETENCY_RE.match(ln) or _DIFF_HEADING_RE.match(ln)
                or _KEY_HEAD_RE.match(ln)):
            return False
        if (_OPT_RE.match(ln) or _PUNCT_ONLY_RE.match(ln)
                or _BARE_NUM_RE.match(ln)):
            return False
        return True

    def _marked_stem_at(i: int) -> bool:
        """Line i is a plausible unnumbered stem whose next non-empty
        line is an «الف)» option line. Prose is never followed by an
        «الف)» line except as a question stem."""
        ln = _clean(lines[i][1])
        if not ln or len(ln) < 3 or not _is_plain(ln):
            return False
        nxt = _next_idx(i + 1)
        if nxt is None:
            return False
        m = _OPT_RE.match(_clean(lines[nxt][1]))
        return bool(m) and _norm_option_letter(m.group(1)) == "A"

    def _bare_run_ok(i: int) -> bool:
        """Line i starts a run of bare-option questions: groups of a
        stem + 4 plain lines, ending at a heading, a key section, a
        marked stem, or the end of the text."""
        j = i
        while True:
            idxs: list[int] = []
            k = j
            for _ in range(5):
                k = _next_idx(k)
                if k is None:
                    return False
                idxs.append(k)
                k += 1
            if not _is_plain(_clean(lines[idxs[0]][1])):
                return False
            for t in idxs[1:]:
                if not _is_plain(_clean(lines[t][1])):
                    return False
            nxt = _next_idx(idxs[4] + 1)
            if nxt is None:
                return True
            nln = _clean(lines[nxt][1])
            if (_COMPETENCY_RE.match(nln) or _DIFF_HEADING_RE.match(nln)
                    or _KEY_HEAD_RE.match(nln)):
                return True
            if _marked_stem_at(nxt):
                return True
            if _is_plain(nln):
                j = nxt
                continue
            return False

    for li, (page_no, raw_line) in enumerate(lines):
        line = _clean(raw_line)
        if not line or _PAGE_MARK_RE.match(line):
            continue
        comp = _COMPETENCY_RE.match(line)
        if comp:
            flush()
            in_key_section = False
            in_section = True
            section_base = len(rows)
            section_numbered = False
            title = _clean(comp.group(2))
            cur_chapter = title or None
            cur_difficulty = None
            continue
        diff = _DIFF_HEADING_RE.match(line)
        if diff:
            if in_key_section:
                # Grouping sub-heading inside a key section — the key
                # entries stay positional; the heading changes nothing.
                continue
            cur_difficulty = _DIFF_MAP[diff.group(1)]
            continue
        key_head = _KEY_HEAD_RE.match(line)
        if key_head:
            # A key section is a heading line on its own ("پاسخنامه",
            # "کلید سوالات"), NOT any line that merely contains the word
            # "کلید" (e.g. "کلید دستگاه را خاموش کن" is an option).
            flush()
            in_key_section = True
            key_base = section_base
            key_pos = 0
            for n, letter in parse_key_text(key_head.group(2) or "").items():
                key[n if section_numbered else key_base + n] = letter
            continue
        if in_key_section:
            m = _BARE_KEY_RE.match(line)
            if m:
                letter = _norm_option_letter(m.group(1))
                if letter:
                    key_pos += 1
                    key[key_base + key_pos] = letter
                continue
            pairs = parse_key_text(line)
            if pairs:
                for n, letter in pairs.items():
                    # Numbered sections: pairs name printed numbers
                    # (today's global behaviour). Unnumbered sections:
                    # pairs name positions inside the section.
                    key[n if section_numbered else key_base + n] = letter
                continue
            m = _Q_START_RE.match(line)
            if m and len(_clean(m.group(2))) > 8 and not _KEY_PAIR_RE.match(line):
                in_key_section = False
            else:
                continue
        if cur is not None and bare_mode and len(cur["options"]) < 4:
            if _OPT_RE.match(line):
                pass  # marked option inside a bare block: normal branch
            elif _is_plain(line):
                cur["options"].append(line)
                cur["_option_refs"].append([(li, None)])
                if len(cur["options"]) > 4:
                    cur["options"] = cur["options"][:4]
                    cur["_option_refs"] = cur["_option_refs"][:4]
                continue
            else:
                flush()
        # Several options on one line (the Shinion layout: 4, 2 or 1
        # per line): split at each option marker. This must run
        # BEFORE the single-option branch, which would otherwise
        # swallow the whole row as option الف's text.
        if cur is not None and len(cur["options"]) < 4 \
                and len(_OPT_INLINE_RE.findall(line)) >= 2:
            parts = _OPT_INLINE_RE.split(line)
            # split() yields [before, letter, text, letter, text, ...]
            ordinal = -1
            for i in range(1, len(parts) - 1, 2):
                ordinal += 1
                text = _option_text(parts[i + 1])
                if text:
                    cur["options"].append(text)
                    cur["_option_refs"].append([(li, ordinal)])
            if len(cur["options"]) > 4:
                cur["options"] = cur["options"][:4]
                cur["_option_refs"] = cur["_option_refs"][:4]
            continue
        m = _OPT_RE.match(line)
        if m and cur is not None and len(cur["options"]) < 4:
            letter = _norm_option_letter(m.group(1))
            text = _option_text(m.group(2))
            if letter and text:
                # Options must arrive in الف/ب/ج/د order; a repeat starts
                # a new option only if we already have all four.
                cur["options"].append(text)
                markers = option_markers(line)
                cur["_option_refs"].append(
                    [(li, 0 if markers else None)])
                if len(cur["options"]) > 4:
                    cur["options"] = cur["options"][:4]
                    cur["_option_refs"] = cur["_option_refs"][:4]
            continue
        m = _Q_START_RE.match(line)
        if m:
            try:
                num = int(_digits(m.group(2)))
            except ValueError:
                continue
            stem = _clean(m.group(3))
            # "PH -451 به چند واحد..." — a Latin token before the number
            # is part of the stem, not the number.
            if m.group(1):
                stem = (m.group(1) + " " + stem).strip()
            if len(stem) < 3:
                continue
            flush()
            last_num = num
            section_numbered = True
            cur = {"number": num, "question_text": stem,
                   "options": [], "_option_refs": [],
                   "source_page": page_no,
                   "explanation": None, "image_name": None,
                   "difficulty": cur_difficulty, "chapter": cur_chapter}
            continue
        m = _BARE_NUM_RE.match(line)
        if m:
            # Bare number: a question number on its own line. The real
            # layout is "451" then a lone "-" line then the stem — the
            # dash line is the signal that separates it from a page
            # number or a stray number inside a stem. Question numbers
            # also rise monotonically, so a number that does not exceed
            # the last question number is never a new question.
            try:
                num = int(_digits(m.group(1)))
            except ValueError:
                continue
            nxt = _clean(lines[li + 1][1]) if li + 1 < len(lines) else ""
            if num > last_num and _PUNCT_ONLY_RE.match(nxt):
                flush()
                last_num = num
                section_numbered = True
                cur = {"number": num, "question_text": "",
                       "options": [], "_option_refs": [],
                       "source_page": page_no,
                       "explanation": None, "image_name": None,
                       "difficulty": cur_difficulty, "chapter": cur_chapter}
            continue
        if _PUNCT_ONLY_RE.match(line):
            continue
        # Unnumbered question: a bare stem whose next non-empty line is
        # an «الف)» option, or (inside a competency section only) a stem
        # starting a run of bare-option questions. Only between
        # questions — a line inside an unfinished question is a
        # continuation, never a new stem.
        if cur is None or len(cur["options"]) == 4:
            if _marked_stem_at(li):
                flush()
                last_num += 1
                cur = {"number": last_num, "question_text": line,
                       "options": [], "_option_refs": [],
                       "source_page": page_no,
                       "explanation": None, "image_name": None,
                       "difficulty": cur_difficulty, "chapter": cur_chapter}
                continue
            if in_section and _bare_run_ok(li):
                flush()
                last_num += 1
                cur = {"number": last_num, "question_text": line,
                       "options": [], "_option_refs": [],
                       "source_page": page_no,
                       "explanation": None, "image_name": None,
                       "difficulty": cur_difficulty, "chapter": cur_chapter}
                bare_mode = True
                continue
        if cur is not None:
            expl = _EXPL_RE.match(line)
            if expl:
                cur["explanation"] = (cur.get("explanation") or "") + " " + _clean(expl.group(2))
                cur["explanation"] = cur["explanation"].strip()
                continue
            # Continuation of the stem (or of the last option) when the
            # line is plain text: append to the stem if no option yet,
            # else to the last option.
            if not cur["options"]:
                cur["question_text"] += " " + line
            else:
                cur["options"][-1] += " " + line
                if cur["_option_refs"]:
                    cur["_option_refs"][-1].append((li, None))
    flush()

    for row in rows:
        row["correct_option"] = key.get(row["number"])
        # Image question: the stem refers to a figure and the page holds
        # exactly one real book image -> attach it (review still decides).
        if any(w in row["question_text"] for w in _IMAGE_WORDS):
            names = [n for n in images_by_page.get(row["source_page"], []) if n]
            if len(names) == 1:
                row["image_name"] = names[0]
    return rows, rejected


# --------------------------------------------------------------------------
# descriptive questions (mode=extract): printed with no options (or
# fewer than 4) and no answer key — a «سوال تشریحی». The Mini App
# cannot store one in ``questions`` (option_a..d + correct_option are
# NOT NULL), so extract mode reports them separately and the Mini App
# stages them, then designs a four-choice question from each with AI
# (see descriptive_to_mcq). Deterministic parsing, no AI here.
# --------------------------------------------------------------------------

# A line that opens a descriptive question without a number: it ends
# with a question mark, or it starts with a question/task word.
_TASK_WORDS = (
    "چیست", "چگونه", "چرا", "کدام", "چه", "کجا", "نام ببرید",
    "ذکر کنید", "توضیح دهید", "شرح دهید", "بیان کنید", "مقایسه کنید",
    "تفاوت", "محاسبه کنید", "بنویسید", "تعریف کنید", "مثال بزنید",
    "بررسی کنید", "تحلیل کنید", "فهرست کنید", "مشخص کنید", "تعیین کنید",
    "رسم کنید", "حل کنید", "مزایا", "معایب", "عوامل", "مراحل", "انواع",
    "ویژگی", "کاربرد", "نقش", "اهمیت", "علل", "پیامد",
)
_DESCRIPTIVE_MIN_LEN = 10
_DESCRIPTIVE_MAX_LEN = 2000
_DESCRIPTIVE_MAX_ROWS = 500


def parse_descriptive_text(result: dict) -> list[dict]:
    """Find descriptive questions in extracted pages.

    A block is descriptive when it looks like a question but carries
    no complete set of 4 options and no key:

    * numbered (``1. <stem>`` or a bare number + dash + stem lines)
      with fewer than 4 option lines after it — a printed MCQ with
      all 4 options is the parser's job, never a descriptive row;
    * unnumbered: a question-like line (ends with «؟» or opens with a
      task word) whose following lines hold fewer than 4 options —
      except inside a «سوالات شایستگی» section, where a stem + 4 plain
      lines is a bare-option MCQ and belongs to the parser.

    Partial options (1–3 printed lines) stay inside the staged text
    so the reviewer sees the whole original question; the AI designs
    the full set of 4. Key sections, headings, page markers and bare
    key letters are never questions. Returns [{number|None,
    question_text, chapter|None, difficulty|None, source_page}].
    """
    lines = _page_lines(result)
    out: list[dict] = []
    seen: set[str] = set()
    cur_chapter: str | None = None
    cur_difficulty: str | None = None
    in_section = False
    in_key_section = False

    def _is_plain(ln: str) -> bool:
        if not ln or _PAGE_MARK_RE.match(ln):
            return False
        if (_COMPETENCY_RE.match(ln) or _DIFF_HEADING_RE.match(ln)
                or _KEY_HEAD_RE.match(ln)):
            return False
        if (_OPT_RE.match(ln) or _PUNCT_ONLY_RE.match(ln)
                or _BARE_NUM_RE.match(ln)):
            return False
        return True

    def _next_idx(i: int) -> int | None:
        while i < len(lines):
            ln = _clean(lines[i][1])
            if ln and not _PAGE_MARK_RE.match(ln):
                return i
            i += 1
        return None

    def _marked_stem_at(i: int) -> bool:
        ln = _clean(lines[i][1])
        if not ln or len(ln) < 3 or not _is_plain(ln):
            return False
        nxt = _next_idx(i + 1)
        if nxt is None:
            return False
        m = _OPT_RE.match(_clean(lines[nxt][1]))
        return bool(m) and _norm_option_letter(m.group(1)) == "A"

    def _bare_run_ok(i: int) -> bool:
        """Line i starts a run of bare-option MCQ groups (stem + 4
        plain lines) — the parser's territory, never descriptive."""
        j = i
        while True:
            idxs: list[int] = []
            k = j
            for _ in range(5):
                k = _next_idx(k)
                if k is None:
                    return False
                idxs.append(k)
                k += 1
            if not _is_plain(_clean(lines[idxs[0]][1])):
                return False
            for t in idxs[1:]:
                if not _is_plain(_clean(lines[t][1])):
                    return False
            nxt = _next_idx(idxs[4] + 1)
            if nxt is None:
                return True
            nln = _clean(lines[nxt][1])
            if (_COMPETENCY_RE.match(nln) or _DIFF_HEADING_RE.match(nln)
                    or _KEY_HEAD_RE.match(nln)):
                return True
            if _marked_stem_at(nxt):
                return True
            if _is_plain(nln):
                j = nxt
                continue
            return False

    def _skip_bare_run(j: int) -> int:
        """Index just past a bare-option MCQ run starting at j."""
        while True:
            idxs: list[int] = []
            k = j
            for _ in range(5):
                k = _next_idx(k)
                if k is None:
                    return len(lines)
                idxs.append(k)
                k += 1
            nxt = _next_idx(idxs[4] + 1)
            if nxt is None:
                return len(lines)
            nln = _clean(lines[nxt][1])
            if (_COMPETENCY_RE.match(nln) or _DIFF_HEADING_RE.match(nln)
                    or _KEY_HEAD_RE.match(nln)):
                return nxt
            if _marked_stem_at(nxt):
                return nxt
            if _is_plain(nln):
                j = nxt
                continue
            return nxt

    def _collect_block(j: int, first: str) -> tuple[str, int, int]:
        """Gather a block's continuation lines from index j.

        Stops at a heading, a key section, a question start, a bare
        number or a bare key letter. Returns (text, next_index,
        option_count): the option lines are consumed (up to 4) and
        kept inside the text when fewer than 4 — the reviewer must
        see the whole original question."""
        parts = [first] if first else []
        opt_count = 0
        while j < len(lines):
            ln = _clean(lines[j][1])
            if not ln or _PAGE_MARK_RE.match(ln):
                j += 1
                continue
            if (_COMPETENCY_RE.match(ln) or _DIFF_HEADING_RE.match(ln)
                    or _KEY_HEAD_RE.match(ln) or _Q_START_RE.match(ln)
                    or _BARE_NUM_RE.match(ln) or _BARE_KEY_RE.match(ln)):
                break
            if _OPT_RE.match(ln) or len(_OPT_INLINE_RE.findall(ln)) >= 2:
                # Options on one line count as all their markers
                # (الف) … ب) … ج) … د) is 4 options, not 1).
                markers = _OPT_INLINE_RE.findall(ln)
                opt_count += len(markers) if len(markers) >= 2 else 1
                parts.append(ln)
                j += 1
                continue
            if _is_plain(ln):
                # A question-like line ends the block when the text so
                # far already ends a sentence ("...؟" / "... ."): two
                # questions on consecutive lines stay two rows instead
                # of merging into one. A mid-sentence continuation
                # (no final punctuation yet) still joins the stem.
                if (parts and _is_question_like(ln)
                        and re.search(r"[؟?.!]\s*$", parts[-1])):
                    break
                parts.append(ln)
                j += 1
                continue
            break
        text = _clean(" ".join(parts))
        return text, j, opt_count

    def _is_question_like(ln: str) -> bool:
        stripped = re.sub(r"^[\s\-–—•\)\.]+" , "", ln)
        if stripped.endswith(("؟", "?")):
            return True
        return any(stripped.startswith(w) for w in _TASK_WORDS)

    def _emit(num: int | None, text: str, page_no: int | None) -> None:
        if len(out) >= _DESCRIPTIVE_MAX_ROWS:
            return
        norm = _clean(text)
        if not norm or len(norm) < _DESCRIPTIVE_MIN_LEN:
            return
        if len(norm) > _DESCRIPTIVE_MAX_LEN:
            return
        if norm in seen:
            return
        seen.add(norm)
        out.append({
            "number": num,
            "question_text": norm,
            "chapter": cur_chapter,
            "difficulty": cur_difficulty,
            "source_page": page_no,
        })

    i = 0
    while i < len(lines):
        page_no, raw_line = lines[i]
        line = _clean(raw_line)
        if not line or _PAGE_MARK_RE.match(line):
            i += 1
            continue
        comp = _COMPETENCY_RE.match(line)
        if comp:
            in_key_section = False
            in_section = True
            cur_chapter = _clean(comp.group(2)) or None
            cur_difficulty = None
            i += 1
            continue
        diff = _DIFF_HEADING_RE.match(line)
        if diff:
            if not in_key_section:
                cur_difficulty = _DIFF_MAP[diff.group(1)]
            i += 1
            continue
        key_head = _KEY_HEAD_RE.match(line)
        if key_head:
            in_key_section = True
            i += 1
            continue
        if in_key_section:
            m = _Q_START_RE.match(line)
            if m and len(_clean(m.group(3))) > 8 and not _KEY_PAIR_RE.match(line):
                in_key_section = False
            else:
                i += 1
                continue
        m = _Q_START_RE.match(line)
        if m:
            try:
                num = int(_digits(m.group(2)))
            except ValueError:
                num = None
            stem = _clean(m.group(3))
            if m.group(1):
                stem = (m.group(1) + " " + stem).strip()
            if len(stem) >= 3:
                text, nxt, opts = _collect_block(i + 1, stem)
                # A 4-option block is a printed MCQ, not descriptive;
                # a 4-digit number is a year, not a question number.
                if opts < 4 and (num is None or num <= 999
                                 or _is_question_like(text)):
                    _emit(num, text, page_no)
                i = nxt if nxt > i else i + 1
                continue
            i += 1
            continue
        m = _BARE_NUM_RE.match(line)
        if m:
            try:
                num = int(_digits(m.group(1)))
            except ValueError:
                i += 1
                continue
            nxt = _next_idx(i + 1)
            if nxt is not None and _PUNCT_ONLY_RE.match(_clean(lines[nxt][1])):
                text, nxt2, opts = _collect_block(nxt + 1, "")
                if text and opts < 4 and (num <= 999 or _is_question_like(text)):
                    _emit(num, text, page_no)
                i = nxt2 if nxt2 > i else i + 1
                continue
            i += 1
            continue
        if _is_plain(line) and _is_question_like(line):
            if in_section and _bare_run_ok(i):
                i = _skip_bare_run(i)
                continue
            text, nxt, opts = _collect_block(i + 1, line)
            if opts < 4:
                _emit(None, text, page_no)
            i = nxt if nxt > i else i + 1
            continue
        i += 1
    return out


_DESCRIPTIVE_SYSTEM = (
    "تو طراح سوال آزمون چهارگزینه‌ای هستی. فقط از متن سوال تشریحی "
    "داده‌شده استفاده کن؛ هیچ نکته‌ای از بیرون اضافه نکن. اگر از روی "
    "سوال جواب قطعی درنمی‌آید، حدس نزن."
)


def descriptive_to_mcq(provider_or_list, text: str,
                       context: dict | None = None) -> dict:
    """Design one four-choice question from a descriptive question.

    ``provider_or_list`` is the configured failover chain (the same
    chain explanation writing uses); ``text`` is the original
    descriptive question; ``context`` carries field/subject/chapter/
    topic/difficulty for grounding. Returns the Mini App question
    shape {question_text, option_a..d, correct_option, explanation}.
    Raises :class:`ExamQuestionsError` with a Persian reason when no
    provider is configured, every provider fails, the model cannot
    derive a definite answer (never guess — the row stays staged as
    failed), or the reply is not a valid four-choice question. No
    fabricated options or answers ever leave this function.
    """
    if provider_or_list is None or (
            isinstance(provider_or_list, list) and not provider_or_list):
        raise ExamQuestionsError(
            "هیچ ارائه‌دهنده‌ای برای هوش مصنوعی پیکربندی نشده است — "
            "در تب هوش مصنوعی پنل، ارائه‌دهنده اضافه کن.")
    text = re.sub(r"\s+", " ", str(text or "")).strip()
    if not text:
        raise ExamQuestionsError("متن سوال تشریحی خالی است.")
    ctx = context or {}
    ctx_lines = []
    for label, key in (("رشته", "field"), ("درس", "subject"),
                       ("فصل", "chapter"), ("مبحث", "topic")):
        value = str(ctx.get(key) or "").strip()
        if value:
            ctx_lines.append(f"{label}: {value}")
    context_part = ("\n".join(ctx_lines) + "\n") if ctx_lines else ""
    user = (
        f"{context_part}سوال تشریحی:\n{text}\n\n"
        "از روی همین سوال، یک سوال چهارگزینه‌ای استاندارد طراحی کن و فقط "
        "همین شیء JSON را برگردان:\n"
        '{"answerable": true, "question_text": "...", '
        '"options": ["...", "...", "...", "..."], '
        '"correct_option": "A", "explanation": "..."}\n'
        "قوانین: دقیقاً ۴ گزینهٔ متفاوت و هم‌جنس که فقط یکی درست باشد؛ "
        "گزینه‌های غلط باورپذیر و از همان مبحث باشند؛ توضیح در ۱ تا ۲ "
        "جملهٔ فارسی بگو چرا گزینهٔ درست، درست است؛ برای ریاضی جواب "
        "باید با محاسبهٔ دقیق به دست آید. اگر از روی سوال جواب قطعی "
        "درنمی‌آید، به‌جای حدس این را برگردان:\n"
        '{"answerable": false, "reason": "..."}'
    )
    try:
        data = parse_json_response(_call_ai(provider_or_list,
                                            _DESCRIPTIVE_SYSTEM, user))
    except AIProviderError as exc:
        raise ExamQuestionsError(str(exc)) from exc
    if not isinstance(data, dict):
        raise ExamQuestionsError(
            "پاسخ هوش مصنوعی معتبر نیست — دوباره تلاش کن")
    if data.get("answerable") is False:
        reason = re.sub(r"\s+", " ", str(data.get("reason") or "")).strip()
        suffix = f": {reason[:200]}" if reason else ""
        raise ExamQuestionsError(
            "از روی این سوال جواب قطعی درنمی‌آید" + suffix +
            " — بازبین باید خودش سوال چهارگزینه‌ای بسازد.")
    q_text = re.sub(r"\s+", " ",
                    str(data.get("question_text") or "")).strip()
    expl = re.sub(r"\s+", " ", str(data.get("explanation") or "")).strip()
    raw_opts = data.get("options")
    if isinstance(raw_opts, dict):
        raw_opts = [raw_opts.get(k) for k in ("a", "b", "c", "d")]
    if not isinstance(raw_opts, list) or len(raw_opts) != 4:
        raise ExamQuestionsError(
            "پاسخ هوش مصنوعی معتبر نیست — دوباره تلاش کن")
    opts = [re.sub(r"\s+", " ", str(o or "")).strip() for o in raw_opts]
    if len(set(opts)) != 4 or any(not o for o in opts):
        raise ExamQuestionsError(
            "پاسخ هوش مصنوعی معتبر نیست — دوباره تلاش کن")
    corr = _norm_option_letter(str(data.get("correct_option") or ""))
    if not corr or not q_text or not expl:
        raise ExamQuestionsError(
            "پاسخ هوش مصنوعی معتبر نیست — دوباره تلاش کن")
    return {
        "question_text": q_text,
        "option_a": opts[0], "option_b": opts[1],
        "option_c": opts[2], "option_d": opts[3],
        "correct_option": corr, "explanation": expl,
    }


# --------------------------------------------------------------------------
# image input (a photo of questions -> OCR through the PDF path)
# --------------------------------------------------------------------------

def wrap_image_to_pdf(data: bytes, out_path: Path) -> None:
    """Wrap a single image into a one-page PDF so the normal PDF/OCR
    extraction can read it (Tesseract fas+eng+ara for scanned pages)."""
    import fitz  # PyMuPDF, already a Doc Extractor dependency

    doc = fitz.open()
    try:
        pix_page = fitz.open(stream=data, filetype="png")
        rect = pix_page[0].rect
        page = doc.new_page(width=rect.width, height=rect.height)
        page.insert_image(rect, stream=data)
        doc.save(str(out_path))
    finally:
        doc.close()


# --------------------------------------------------------------------------
# AI: classification, generation, explanations
# --------------------------------------------------------------------------

_GENERATE_SYSTEM = (
    "شما طراح حرفه‌ای سؤال چهارگزینه‌ای آموزشی به زبان فارسی هستید و فقط "
    "یک آرایه JSON معتبر برمی‌گردانید."
)

_CLASSIFY_SYSTEM = (
    "شما دسته‌بندی‌کنندهٔ محتوای آموزشی هستید و فقط یک شیء JSON معتبر "
    "برمی‌گردانید."
)

_EXPLAIN_SYSTEM = (
    "شما معلم هستید و فقط یک آرایه JSON معتبر برمی‌گردانید."
)


def _generate_prompt(grade: str, subject: str, chapter: str, chunk: str,
                     angle: str) -> str:
    return (
        f"شما طراح حرفه‌ای سؤال چهارگزینه‌ای آموزشی به زبان فارسی برای "
        f"دانش‌آموزان پایه «{grade}» هستید.\n"
        f"📚 کتاب: «{subject}» | 📖 بخش/درس: «{chapter}»\n\n"
        "⚠️ قوانین بسیار مهم (نقض = رد کامل پاسخ):\n"
        "1. فقط و فقط از محتوای متن زیر سؤال بساز. هیچ سؤالی از دانش عمومی، "
        "دروس دیگر یا کتاب‌های دیگر نساز.\n"
        "2. تمام سؤال‌ها باید به درس و مبحث بالا مربوط باشند.\n"
        "3. اگر متن زیر واقعاً به درس بالا مربوط نیست، به جای سؤال، آرایه "
        "خالی [] برگردان.\n"
        "4. سؤال‌ها کاملاً خودکفا و متنی باشند؛ به هیچ شکل، نمودار، جدول یا "
        "تصویری ارجاع نده.\n"
        "5. در سؤال‌های ریاضی فقط از عددها و گام‌های خود متن استفاده کن و "
        "جواب درست را با همان متن بسنج؛ دقت ریاضی خیلی مهم است.\n\n"
        "📐 دقیقاً 8 سؤال چهارگزینه‌ای جدید و غیرتکرار با این ترکیب دشواری "
        "بساز: 3 آسان، 3 متوسط، 2 سخت.\n"
        f"زاویه تمرکز: {angle}\n\n"
        "فرمت خروجی: فقط یک آرایه JSON معتبر با این کلیدها:\n"
        '  q_type (همیشه "MCQ"),\n'
        '  difficulty ("EASY"|"MEDIUM"|"HARD"),\n'
        "  question_text (فارسی، با ۴ گزینه مجزا),\n"
        "  options (آرایه ۴ رشته‌ای غیرتکراری),\n"
        '  correct_option ("1"|"2"|"3"|"4"),\n'
        "  explanation (فارسی، ۱ تا ۲ جمله: چرا گزینهٔ درست، درست است),\n"
        '  needs_image (همیشه false),\n'
        '  image_prompt (همیشه رشتهٔ خالی)\n\n'
        "متن مرجع (فقط از این متن سؤال بساز):\n" + chunk
    )


_ANGLES = [
    "مفاهیم اصلی، تعاریف و ویژگی‌های مهم در متن",
    "علت و معلول، مقایسه و بررسی در زندگی روزمره",
    "فعالیت‌ها، نکته‌ها و پرسش‌های تحلیلی",
    "نقاط جزئی، مثال‌های کاربردی و تشخیص درست یا نادرست",
    "کاربرد عملی مفاهیم در مسائل و موقعیت‌های واقعی",
    "ترکیب مفاهیم چند بخش درس با یکدیگر",
    "سوالات چالشی و تفکری برای دانش‌آموزان قوی",
    "مرور و تثبیت با سوالات ساده و متوسط",
]


def _chapter_spans(result: dict) -> list[dict]:
    """Cut the book at its «فصل ...» headings, in block order.

    Returns [{title, start_page, segments: [(page, text)]}]. Unlike the
    page-range split in ``split_chapters`` (built for the interactive
    book, where two chapters never share a page), this keeps chapters
    that start on the same page — a short book or a Word file can hold
    several chapters on one page. Empty when the book has no «فصل»
    headings at all (then the caller falls back to ``split_chapters``).
    """
    spans: list[dict] = []
    cur: dict | None = None
    for page in result.get("pages", []) or []:
        for block in page.get("blocks", []) or []:
            text = block.get("text") or ""
            if block.get("type") == "heading" and text.strip() \
                    and _is_chapter_heading(text):
                cur = {"title": text.strip(),
                       "start_page": page.get("page"),
                       "segments": []}
                spans.append(cur)
                continue
            if cur is None:
                continue
            if block.get("type") in ("text", "heading") and text.strip():
                cur["segments"].append((page.get("page"), text))
            elif block.get("type") == "table":
                rows = block.get("rows") or []
                cur["segments"].append(
                    (page.get("page"),
                     "\n".join(" | ".join(r) for r in rows)))
    return [s for s in spans if s["segments"]]


def _chunk_with_pages(pages: list[dict], size: int = CHUNK_SIZE,
                      overlap: int = CHUNK_OVERLAP) -> list[dict]:
    """Split page texts into ~size-char chunks with overlap.

    Each chunk carries the page it starts on (source_page) so review can
    trace every generated question back to the book.
    """
    segments: list[tuple[int, str]] = []
    for page in pages:
        text = "\n".join(
            (b.get("text") or "") for b in page.get("blocks", [])
            if b.get("type") in ("text", "heading") and (b.get("text") or "").strip())
        if text.strip():
            segments.append((page.get("page"), text))
    if not segments:
        return []
    full = "\n".join(t for _, t in segments)
    # page number for every character offset in `full`
    offsets: list[tuple[int, int]] = []
    pos = 0
    for page_no, text in segments:
        offsets.append((pos, page_no))
        pos += len(text) + 1
    chunks: list[dict] = []
    start = 0
    while start < len(full):
        end = min(start + size, len(full))
        page_no = offsets[0][1]
        for off, pg in offsets:
            if off <= start:
                page_no = pg
            else:
                break
        chunks.append({"text": full[start:end], "start_page": page_no})
        if end >= len(full):
            break
        start = max(end - overlap, start + 1)
    return chunks


def _validate_generated(item: dict, grade: str, subject: str,
                        chapter: str, source_page: int | None) -> dict | None:
    """Validate one model row into the Mini App shape, or None."""
    if not isinstance(item, dict):
        return None
    q_text = re.sub(r"\s+", " ", str(item.get("question_text") or item.get("question") or "")).strip()
    expl = str(item.get("explanation") or "").strip()
    raw_opts = item.get("options")
    if isinstance(raw_opts, dict):
        raw_opts = [raw_opts.get(k) for k in ("a", "b", "c", "d")]
    if not isinstance(raw_opts, list) or len(raw_opts) != 4:
        return None
    opts = [re.sub(r"\s+", " ", str(o or "")).strip() for o in raw_opts]
    if len(set(opts)) != 4 or any(not o for o in opts):
        return None
    corr = _norm_option_letter(str(item.get("correct_option") or item.get("answer") or ""))
    if not corr:
        return None
    diff = _DIFF_FROM_MODEL.get(str(item.get("difficulty") or "MEDIUM").strip().upper(), "medium")
    if not q_text or not expl:
        return None
    return {
        "grade": grade, "subject": subject, "chapter": chapter,
        "difficulty": diff, "question_text": q_text,
        "option_a": opts[0], "option_b": opts[1],
        "option_c": opts[2], "option_d": opts[3],
        "correct_option": corr, "explanation": expl,
        "image_url": None, "source_page": source_page,
    }


def _call_ai(provider_or_list, system: str, user: str) -> str:
    """One chat call through a single Provider or a provider list.

    A list goes through :func:`complete_with_fallback` (tries each
    provider in order); a single Provider goes through
    :func:`complete`. Every AI call site in this module uses this so a
    per-job ``ai_providers`` list works the same as the env default."""
    if isinstance(provider_or_list, list):
        text, _ = complete_with_fallback(provider_or_list, system, user)
        return text
    return complete(provider_or_list, system, user)


def _classify(provider: Provider | list[Provider] | None, text: str,
              grade: str, subject: str,
              chapter: str) -> tuple[str, str, str]:
    """Fill missing grade/subject/chapter from the text with one AI call.
    Falls back to the given values (or a plain default) when AI is off.
    When every provider in a list fails, the all-fail reason is raised
    (the job must fail with the Persian reason, not silently proceed
    without grade/subject).
    """
    if grade and subject and chapter:
        return grade, subject, chapter
    if provider is None:
        return grade or "", subject or "", chapter or ""
    sample = text[:1500]
    prompt = (
        "متن زیر از یک کتاب آموزشی است. پایهٔ تحصیلی، نام درس و نام فصل/بخش "
        "آن را حدس بزن و فقط همین شیء JSON را برگردان:\n"
        '{"grade": "...", "subject": "...", "chapter": "..."}\n'
        "اگر چیزی را نمی‌دانی، رشتهٔ خالی بگذار. متن:\n" + sample
    )
    try:
        data = parse_json_response(_call_ai(provider, _CLASSIFY_SYSTEM, prompt))
        if isinstance(data, dict):
            grade = grade or str(data.get("grade") or "").strip()
            subject = subject or str(data.get("subject") or "").strip()
            chapter = chapter or str(data.get("chapter") or "").strip()
    except AIProviderError as exc:
        if getattr(exc, "all_failed", False):
            raise ExamQuestionsError(str(exc)) from exc
        logger.warning("classify failed: %s", exc)
    return grade, subject, chapter


def _explain_batch(provider: Provider | list[Provider] | None,
                   rows: list[dict]) -> dict[int, str]:
    """One AI call for up to 8 explanations, grounded in the questions.

    Returns {question_number: explanation}. Empty when AI is unavailable
    or the reply is unusable. When every provider in a list fails, the
    all-fail reason is raised instead — the caller decides what that
    means: ``mode == "generate"`` (via _generate_from_chunks) and the
    in-book path treat it as fatal, while the ``mode == "extract"``
    caller catches it and accepts the rows with an empty explanation
    (explanations are best-effort there, never a reason to fail).
    """
    if provider is None or not rows:
        return {}
    items = [{
        "number": r["number"],
        "question": r["question_text"],
        "options": {"A": r["option_a"], "B": r["option_b"],
                    "C": r["option_c"], "D": r["option_d"]},
        "correct": r["correct_option"],
    } for r in rows]
    prompt = (
        "برای هر سؤال زیر، در ۱ تا ۲ جملهٔ فارسی توضیح بده چرا گزینهٔ درست، "
        "درست است. فقط از خود سؤال و گزینه‌ها استفاده کن؛ چیزی از بیرون "
        "اضافه نکن. فقط همین آرایه JSON را برگردان:\n"
        '[{"number": 1, "explanation": "..."}]\n\n'
        + json.dumps(items, ensure_ascii=False)
    )
    try:
        data = parse_json_response(_call_ai(provider, _EXPLAIN_SYSTEM, prompt))
    except AIProviderError as exc:
        if getattr(exc, "all_failed", False):
            raise ExamQuestionsError(str(exc)) from exc
        logger.warning("explain batch failed: %s", exc)
        return {}
    out: dict[int, str] = {}
    if isinstance(data, list):
        for item in data:
            if not isinstance(item, dict):
                continue
            try:
                num = int(item.get("number"))
            except (TypeError, ValueError):
                continue
            expl = str(item.get("explanation") or "").strip()
            if expl:
                out[num] = expl
    return out


_PROOFREAD_SYSTEM = (
    "تو یک ویراستار دقیق زبان فارسی برای سوال‌های آزمون چهارگزینه‌ای "
    "هستی. فقط اشتباه‌های املایی، نگارشی و تایپی را پیشنهاد بده؛ معنای "
    "سوال و گزینه‌ها را تغییر نده. عددها و رقم‌ها را تغییر نده، مگر "
    "اینکه آشکارا تایپی باشند."
)

_ANSWER_SYSTEM = (
    "تو به سوال‌های چهارگزینه‌ای جواب می‌دهی. برای هر سوال فقط یکی از "
    "حروف A یا B یا C یا D را برگردان. اگر از روی صورت سوال و گزینه‌ها "
    "جواب قطعی درنمی‌آید، به‌جای حدس زدن مقدار null بگذار."
)

_PROOFREAD_FIELDS = ("stem", "option_a", "option_b", "option_c",
                     "option_d")
_ANSWER_LETTERS = ("A", "B", "C", "D")


def _proofread_batch(provider_or_list, rows: list[dict]
                     ) -> dict[int, list[dict]]:
    """One AI call for up to 10 questions: spelling/grammar/typo fixes.

    Returns {question_number: [suggestion, ...]} where a suggestion is
    {field, original, suggested, reason} with field one of ``stem`` /
    ``option_a``..``option_d``. A batch whose AI reply is not valid
    JSON contributes nothing (the caller keeps the other batches). A
    suggestion whose original/suggested text is empty is dropped; the
    texts are otherwise returned exactly as the model wrote them —
    digits are never normalized or rewritten here. When every provider
    in a list fails, the all-fail reason is raised as
    :class:`ExamQuestionsError` (the caller fails the whole call);
    a single-provider failure is only logged and yields nothing.
    Nothing is stored or logged here beyond the warning.
    """
    if provider_or_list is None or not rows:
        return {}
    wanted = {r["number"] for r in rows}
    items = [{
        "number": r["number"],
        "question": r["question_text"],
        "options": {"A": r["option_a"], "B": r["option_b"],
                    "C": r["option_c"], "D": r["option_d"]},
    } for r in rows]
    prompt = (
        "سوال‌های زیر را از نظر املا، نگارش و تایپ بازبینی کن. برای هر "
        "سوال فقط اصلاح‌های لازم را پیشنهاد بده؛ اگر سوالی اشکالی ندارد "
        "آن را نیاور. فقط همین JSON را برگردان، بدون هیچ متن دیگری:\n"
        '{"1": [{"field": "stem", "original": "...", "suggested": "...", '
        '"reason": "..."}], ...}\n'
        'مقدار field فقط یکی از این‌هاست: "stem" برای صورت سوال، '
        '"option_a" تا "option_d" برای گزینه‌ها.\n\n'
        + json.dumps(items, ensure_ascii=False)
    )
    try:
        data = parse_json_response(
            complete_any(provider_or_list, _PROOFREAD_SYSTEM, prompt))
    except AIProviderError as exc:
        if getattr(exc, "all_failed", False):
            raise ExamQuestionsError(str(exc)) from exc
        logger.warning("proofread batch failed: %s", exc)
        return {}
    out: dict[int, list[dict]] = {}
    if not isinstance(data, dict):
        return out
    for key, value in data.items():
        try:
            num = int(key)
        except (TypeError, ValueError):
            continue
        if num not in wanted or not isinstance(value, list):
            continue
        suggestions: list[dict] = []
        for item in value:
            if not isinstance(item, dict):
                continue
            field = str(item.get("field") or "").strip()
            if field not in _PROOFREAD_FIELDS:
                continue
            original = item.get("original")
            suggested = item.get("suggested")
            if not isinstance(original, str) or not isinstance(suggested, str):
                continue
            if not original.strip() or not suggested.strip():
                continue
            suggestions.append({
                "field": field,
                # Verbatim: never normalize digits or whitespace here.
                "original": original, "suggested": suggested,
                "reason": str(item.get("reason") or "").strip(),
            })
        if suggestions:
            out[num] = suggestions
    return out


def _answer_batch(provider_or_list, rows: list[dict]
                  ) -> dict[int, str | None]:
    """One AI call for up to 10 questions: answer each four-choice item.

    Returns {question_number: "A"|"B"|"C"|"D"|None} — None means the
    model judged the question undeterminable from stem + options
    (never an invented letter). A batch whose AI reply is not valid
    JSON contributes nothing. When every provider in a list fails,
    the all-fail reason is raised as :class:`ExamQuestionsError`.
    Nothing is stored or logged here beyond the warning.
    """
    if provider_or_list is None or not rows:
        return {}
    wanted = {r["number"] for r in rows}
    items = [{
        "number": r["number"],
        "question": r["question_text"],
        "options": {"A": r["option_a"], "B": r["option_b"],
                    "C": r["option_c"], "D": r["option_d"]},
    } for r in rows]
    prompt = (
        "به هر سوال زیر جواب بده. فقط همین JSON را برگردان، بدون هیچ "
        'متن دیگری: {"1": "A", "2": null, ...}\n'
        "اگر جواب سوالی از روی صورت سوال و گزینه‌ها قطعی نیست، به‌جای "
        "حدس زدن مقدار null بگذار.\n\n"
        + json.dumps(items, ensure_ascii=False)
    )
    try:
        data = parse_json_response(
            complete_any(provider_or_list, _ANSWER_SYSTEM, prompt))
    except AIProviderError as exc:
        if getattr(exc, "all_failed", False):
            raise ExamQuestionsError(str(exc)) from exc
        logger.warning("answer batch failed: %s", exc)
        return {}
    out: dict[int, str | None] = {}
    if not isinstance(data, dict):
        return out
    for key, value in data.items():
        try:
            num = int(key)
        except (TypeError, ValueError):
            continue
        if num not in wanted:
            continue
        if value is None:
            out[num] = None
        elif isinstance(value, str) and value.strip().upper() in _ANSWER_LETTERS:
            out[num] = value.strip().upper()
    return out


def _interleave_by_difficulty(rows: list[dict]) -> list[dict]:
    """Round-robin rows across difficulties (easy, medium, hard, ...).

    The model returns a batch easy-first, so taking the first N rows of
    a batch would skew easy when the per-chapter cap is smaller than
    the batch. Interleaving keeps the TVTO mix (40/40/20) even when
    only part of a batch is used.
    """
    buckets: dict[str, list[dict]] = {"easy": [], "medium": [], "hard": []}
    for row in rows:
        buckets.setdefault(row["difficulty"], []).append(row)
    out: list[dict] = []
    while any(buckets.values()):
        for diff in ("easy", "medium", "hard"):
            if buckets[diff]:
                out.append(buckets[diff].pop(0))
    return out


def _generate_from_chunks(provider: Provider | list[Provider] | None,
                          chunks: list[dict],
                          grade: str, subject: str, chapter: str,
                          count: int) -> tuple[list[dict], list[dict]]:
    """Round-robin Gemini batches over text chunks (v5 shape).

    When every provider in a list fails, the all-fail reason is raised
    (fail fast: retrying the same dead list for every batch wastes
    minutes). A single provider's transient failure still only rejects
    that batch, as before.
    """
    questions: list[dict] = []
    rejected: list[dict] = []
    seen: set[str] = set()
    if provider is None:
        return questions, [{"error": "no AI provider configured"}]
    batches = 0
    idx = 0
    while len(questions) < count and batches < MAX_BATCHES and chunks:
        chunk = chunks[idx % len(chunks)]
        angle = _ANGLES[batches % len(_ANGLES)]
        prompt = _generate_prompt(grade, subject, chapter, chunk["text"], angle)
        try:
            data = parse_json_response(_call_ai(provider, _GENERATE_SYSTEM, prompt))
        except AIProviderError as exc:
            if getattr(exc, "all_failed", False):
                raise ExamQuestionsError(str(exc)) from exc
            logger.warning("generate batch %d failed: %s", batches, exc)
            rejected.append({"error": f"AI batch failed: {exc}"})
            batches += 1
            idx += 1
            continue
        batches += 1
        idx += 1
        if not isinstance(data, list):
            continue
        batch_rows: list[dict] = []
        for item in data:
            row = _validate_generated(item, grade, subject, chapter, chunk["start_page"])
            if row is None:
                rejected.append({"error": "invalid model row (missing text/options/correct/explanation)"})
                continue
            norm = re.sub(r"\s+", " ", row["question_text"]).strip()
            if norm in seen:
                continue
            seen.add(norm)
            batch_rows.append(row)
        for row in _interleave_by_difficulty(batch_rows):
            if len(questions) >= count:
                break
            questions.append(row)
    return questions, rejected


def _classify_or_fallback(mode: str,
                          provider: Provider | list[Provider] | None,
                          text: str, grade: str, subject: str,
                          chapter: str) -> tuple[str, str, str]:
    """Classify via :func:`_classify`, except in extract mode a dead-AI
    failure must not fail the job: fall back to the supplied values
    (the Mini App always sends grade/subject/chapter; AI classification
    is only a convenience there, parsing needs no AI). Generate mode
    keeps the strict behavior — the all-fail reason propagates."""
    try:
        return _classify(provider, text, grade, subject, chapter)
    except ExamQuestionsError:
        if mode == "extract":
            logger.warning("extract: classify AI failed; using supplied "
                           "grade/subject/chapter")
            return grade, subject, chapter
        raise


# --------------------------------------------------------------------------
# orchestrator
# --------------------------------------------------------------------------

def build_exam_questions(result: dict, spec: dict,
                         provider: Provider | list[Provider] | None) -> dict:
    """Run one question job over an extraction ``result``.

    ``spec``: {mode, grade, subject, chapter, chapter_filter, count,
    key_text, key (parsed map)}. ``provider`` is one Provider, a list
    of Providers (tried in order, see :func:`_call_ai`), or None.
    Returns the exam-questions.json payload (``mode`` + ``counts``,
    now including ``without_explanation``). Raises
    :class:`ExamQuestionsError` when the question step cannot run — in
    ``mode == "generate"`` in particular when every provider in a list
    fails, the error carries the Persian all-fail reason naming the
    providers tried. In ``mode == "extract"`` a dead AI never raises:
    classification falls back to the supplied grade/subject/chapter
    and questions are accepted with an empty explanation.
    """
    mode = (spec.get("mode") or "generate").strip().lower()
    if mode not in ("generate", "extract"):
        raise ExamQuestionsError("mode must be generate or extract")
    count = int(spec.get("count") or MCQ_PER_BATCH)
    count = max(1, min(count, MAX_QUESTIONS))
    grade = str(spec.get("grade") or "").strip()
    subject = str(spec.get("subject") or "").strip()
    chapter = str(spec.get("chapter") or "").strip()
    chapter_filter = str(spec.get("chapter_filter") or "").strip()

    pages = result.get("pages", []) or []
    full_text = "\n".join(
        (b.get("text") or "") for p in pages for b in p.get("blocks", [])
        if b.get("type") in ("text", "heading"))
    if not full_text.strip():
        raise ExamQuestionsError("no text found in the file to work with")

    grade, subject, chapter = _classify_or_fallback(
        mode, provider, full_text, grade, subject, chapter)
    if not grade or not subject:
        raise ExamQuestionsError(
            "grade and subject are required (pass them or let AI classify from a text with a clear grade/subject)")
    if not chapter:
        chapter = "عمومی"

    questions: list[dict] = []
    rejected: list[dict] = []
    descriptive: list[dict] = []
    without_explanation = 0
    hidden_ambiguous = 0
    if mode == "extract":
        key = dict(spec.get("key") or {})
        if spec.get("key_text"):
            key.update(parse_key_text(spec["key_text"]))
        rows, parse_rejected = parse_exam_text(result, key)
        # Hidden keys (underline / bold / different color on the
        # correct option — see app/hidden_keys.py). The geometry
        # lives in the source PDF, which main.py passes as
        # spec["_source_pdf_path"] (tests may pass "source_pdf_path").
        # A born-digital PDF also gets a visual-line parse: the
        # extraction result's fragmented block order garbles
        # inline-option layouts, so when the visual parse is at
        # least as complete AND hidden signals are present, it wins
        # (it also carries the per-option segment geometry the
        # signals are judged from). Printed keys are already on the
        # rows at this point and are never overwritten — hidden
        # signals only fill keyless rows.
        analyzer = None
        chosen = result
        pdf_path = spec.get("_source_pdf_path") \
            or spec.get("source_pdf_path")
        if pdf_path and Path(pdf_path).exists():
            analyzer = HiddenKeyAnalyzer(pdf_path)
            visual = analyzer.visual_result()
            if visual is not None and analyzer.has_signals:
                v_rows, v_rejected = parse_exam_text(visual, key)
                if v_rows and len(v_rows) >= len(rows):
                    rows, parse_rejected, chosen = \
                        v_rows, v_rejected, visual
        rejected.extend(parse_rejected)
        try:
            hidden_ambiguous = apply_hidden_keys(
                rows, _page_line_meta(chosen), analyzer)
        finally:
            if analyzer is not None:
                analyzer.close()
        # Descriptive questions (no options / fewer than 4, no key):
        # staged by the Mini App, never inserted as-is. A question
        # the parser already read as a printed MCQ is never staged —
        # overlap is judged on the normalised stem.
        descriptive = parse_descriptive_text(chosen)
        parsed_stems = {_clean(r["question_text"]) for r in rows}
        descriptive = [d for d in descriptive
                       if not any(d["question_text"] == s
                                  or d["question_text"].startswith(s)
                                  or s.startswith(d["question_text"])
                                  for s in parsed_stems)]
        # Explanations are best-effort in extract mode: the questions
        # are printed in the book, parsing them needs no AI. Try one
        # AI batch when a provider list / default is available; when
        # every provider fails (dead quota) or none is configured, do
        # NOT fail the job and do NOT reject the rows — accept them
        # with an empty explanation and count them below.
        need_expl = [r for r in rows if r["correct_option"] and not r.get("explanation")]
        try:
            expl_map = _explain_batch(provider, need_expl) if need_expl else {}
        except ExamQuestionsError as exc:
            logger.warning(
                "extract: explanation AI failed (%s); accepting "
                "questions without explanations", exc)
            expl_map = {}
        for row in rows:
            if not row["correct_option"]:
                # A keyless row keeps what was read (stem, options,
                # chapter, page) so the Mini App can AI-answer it
                # (its rescue needs stem + 4 options) or review can
                # create it by hand pre-filled. Dropping the text
                # here made 219 keyless shinion questions (2026-12-12)
                # unrescuable: rejected with nothing to rescue.
                rejected.append({"number": row["number"],
                                 "error": "no answer key for this question",
                                 "source_page": row["source_page"],
                                 "chapter": row.get("chapter"),
                                 "question_text": row["question_text"],
                                 "options": [row["option_a"], row["option_b"],
                                             row["option_c"], row["option_d"]],
                                 "topic_suggested": row.get("topic_suggested")})
                continue
            expl = (row.get("explanation") or "").strip() or expl_map.get(row["number"], "")
            # Difficulty / chapter from the source headings when the
            # parser found them (tourism-book sections); otherwise the
            # spec values, exactly as before.
            diff = (row.get("difficulty") or "").strip().lower()
            if diff not in _DIFFICULTIES:
                diff = str(spec.get("difficulty") or "medium").strip().lower()
                if diff not in _DIFFICULTIES:
                    diff = "medium"
            q = {
                "grade": grade, "subject": subject,
                "chapter": row.get("chapter") or chapter,
                "difficulty": diff,
                "question_text": row["question_text"],
                "option_a": row["option_a"], "option_b": row["option_b"],
                "option_c": row["option_c"], "option_d": row["option_d"],
                "correct_option": row["correct_option"],
                # Hidden-key origin ("underlined"/"bold"/"colored")
                # when the key came from a signal inside the
                # question; None for a printed key.
                "answer_source": row.get("answer_source"),
                "explanation": expl,
                "image_url": ("images/" + row["image_name"]) if row.get("image_name") else None,
                "source_page": row["source_page"],
            }
            err = validate_miniapp_question(q, require_explanation=False)
            if err:
                rejected.append({"number": row["number"], "error": err})
            else:
                if not expl:
                    without_explanation += 1
                questions.append(q)
    else:
        # Chapters first by block-level «فصل» spans (same-page chapters
        # included); fall back to the page-range split for books whose
        # chapters come from the table of contents instead.
        all_chunks: list[tuple[str, list[dict]]] = []
        spans = _chapter_spans(result)
        if spans:
            if chapter_filter:
                norm = chapter_filter.strip()
                picked = [s for s in spans if norm in (s.get("title") or "")]
                if picked:
                    spans = picked
                else:
                    raise ExamQuestionsError(
                        f"chapter '{chapter_filter}' not found in the book "
                        f"(chapters: {', '.join(s.get('title') or '' for s in spans) or 'none'})")
            for sp in spans:
                by_page: dict[int, list[str]] = {}
                for pg, text in sp["segments"]:
                    by_page.setdefault(pg, []).append(text)
                pages_for_chunk = [
                    {"page": pg, "blocks": [{"type": "text", "text": "\n".join(ts)}]}
                    for pg, ts in sorted(by_page.items())]
                chunks = _chunk_with_pages(pages_for_chunk)
                if chunks:
                    all_chunks.append((sp.get("title") or chapter, chunks))
        else:
            chapters = split_chapters(result)
            if chapter_filter:
                norm = chapter_filter.strip()
                picked = [c for c in chapters if norm in (c.get("title") or "")]
                if picked:
                    chapters = picked
                else:
                    raise ExamQuestionsError(
                        f"chapter '{chapter_filter}' not found in the book "
                        f"(chapters: {', '.join(c.get('title') or '' for c in chapters) or 'none'})")
            if not chapters:
                chapters = [{"index": 1, "title": chapter,
                             "start_page": pages[0].get("page", 1),
                             "end_page": pages[-1].get("page", 1)}]
            for ch in chapters:
                chunks = _chunk_with_pages(
                    [p for p in pages if ch["start_page"] <= p.get("page", 0) <= ch["end_page"]])
                if chunks:
                    all_chunks.append((ch.get("title") or chapter, chunks))
        if not all_chunks:
            raise ExamQuestionsError("no readable chapter text found in the book")
        per_chapter = max(1, count // len(all_chunks))
        for title, chunks in all_chunks:
            if len(questions) >= count:
                break
            got, rej = _generate_from_chunks(
                provider, chunks, grade, subject, title,
                min(per_chapter, count - len(questions)))
            questions.extend(got)
            rejected.extend(rej)

    # Extract mode returns every printed question: the count cap exists
    # for generate mode (each batch is an AI call, at most 40 per job),
    # but extraction is deterministic parsing — a 360-question book
    # must yield all 360 rows, not the first 8. (The Mini App imports
    # at most 500 rows per upload, so a book with more printed
    # questions still needs a follow-up import path.)
    returned = questions if mode == "extract" else questions[:count]
    # Hidden-key counts (always present): per answer_source among
    # the accepted rows, their total, and the rows whose signals
    # were ambiguous/conflicting (left keyless, never guessed).
    # underline_ambiguous is the compatibility alias of
    # hidden_key_ambiguous.
    hidden_counts = {"underlined": 0, "bold": 0, "colored": 0}
    for q in returned:
        if q.get("answer_source") in hidden_counts:
            hidden_counts[q["answer_source"]] += 1
    counts = {"parsed": len(questions) + len(rejected),
              "accepted": len(returned),
              "rejected": len(rejected),
              "without_explanation": without_explanation,
              "descriptive": len(descriptive),
              "hidden_keys": sum(hidden_counts.values()),
              "underline_keys": hidden_counts["underlined"],
              "bold_keys": hidden_counts["bold"],
              "color_keys": hidden_counts["colored"],
              "hidden_key_ambiguous": hidden_ambiguous,
              "underline_ambiguous": hidden_ambiguous}
    return {
        "mode": mode,
        "grade": grade, "subject": subject, "chapter": chapter,
        "source": {"filename": result.get("filename") or "",
                   "pages": len(pages)},
        "questions": returned,
        "rejected": rejected,
        "descriptive": descriptive,
        "counts": counts,
    }

"""Exam-bundle builder: split an extraction into per-lesson chapter files
for the exam system (Doc Extractor -> Google Drive -> Apps Script).

Primary path (the plan's Phase 1): the book's own table of contents
(«فهرست») lists every lesson («درس اوّل: ...») with a printed start
page. Printed page numbers in InDesign PDFs are extracted with
unreliable digit order (some lines reversed, some not, some digits
dropped), so the splitter never trusts them alone:

  1. parse the TOC -> ordered lessons (ordinal, title, digit string);
  2. find body anchors: pages where a lesson title appears as a heading
     (single heading, or two consecutive headings joined);
  3. derive the printed->PDF page offset from the anchors (mode of the
     votes) and assign each lesson a start page, keeping the sequence
     strictly increasing;
  4. split the extracted text per lesson (with ``===== Page N =====``
     markers, exactly like full.txt) and attach the lesson's real book
     images (page range) in an image manifest.

Filenames follow the plan's rule exactly:
``{grade} {subject} {lesson}.txt`` — e.g.
«چهارم مطالعات اجتماعی درس اول همسایه‌ی ما.txt».

Nothing here talks to Google Drive: the bundle is a downloadable ZIP
(chapter files + real images + manifest + Persian README) that the user
drops into the Drive folder ``02_Extracted_Chapters`` (chapter texts)
and ``03_QuestionImages`` (images). No credentials are needed for that,
and no question images are ever AI-generated — only the book's own
extracted images are carried.
"""

from __future__ import annotations

import json
import re
import zipfile
from collections import Counter
from pathlib import Path

__all__ = ["ExamBundleError", "build_exam_bundle", "split_into_chapters"]


class ExamBundleError(Exception):
    """The book cannot be split into chapters (message is user-facing)."""


# Persian ordinals, with the common spelling variants (with/without
# shadda, with ZWNJ). Matching normalizes all of them away.
ORDINALS = [
    "اول", "اوّل", "دوم", "سوم", "چهارم", "پنجم", "ششم", "هفتم", "هشتم",
    "نهم", "دهم", "یازدهم", "دوازدهم", "سیزدهم", "چهاردهم", "پانزدهم",
    "شانزدهم", "هفدهم", "هجدهم", "نوزدهم", "بیستم",
    "بیست‌ویکم", "بیست‌ودوم", "بیست‌وسوم", "بیست‌وچهارم", "بیست‌وپنجم",
    "بیست‌وششم", "بیست‌وهفتم", "بیست‌وهشتم", "بیست‌ونهم", "سی‌ام",
    "سی‌ویکم", "سی‌ودوم",
]

_FA_DIGITS = "۰۱۲۳۴۵۶۷۸۹"
_AR_DIGITS = "٠١٢٣٤٥٦٧٨٩"


# --------------------------------------------------------------------------
# text helpers
# --------------------------------------------------------------------------

_TASHKEEL = set(range(0x064B, 0x0653)) | {0x0670}  # tanwin, harakat,
# shadda, sukun, dagger-alef — deliberately NOT maddah/hamza (0x0653-0x0655):
# stripping those would turn «آ» into «ا» («آمده» -> «امده»).


def strip_diacritics(text: str) -> str:
    """Drop Arabic diacritics (tashkeel) — filenames and matching use the
    plain spelling (e.g. «اوّل» -> «اول», «محلّه‌ی» -> «محله‌ی»),
    while precomposed letters such as «آ» stay intact."""
    return "".join(ch for ch in (text or "") if ord(ch) not in _TASHKEEL)


def _norm(text: str) -> str:
    """Loose comparison form: no diacritics, ZWNJ -> space, no punctuation,
    single spaces."""
    s = strip_diacritics(text or "")
    s = s.replace("\u200c", " ").replace("\u200d", "")
    s = re.sub(r"[؟?!.،:؛()«»\"'\"'ʼ`…\-–—_/\\]", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def _norm_ordinal(token: str) -> str:
    return _norm(token).replace(" ", "")


_ORDINAL_SET = {_norm_ordinal(o) for o in ORDINALS}


def _fix_mirrored_parens(text: str) -> str:
    """RTL-extracted parens come out mirrored — «)۱(» -> «(۱)»."""
    return re.sub(r"\)([^()]+)\(", r"(\1)", text)


def _plain(text: str) -> str:
    """Filename-safe plain spelling: no diacritics, parens fixed, single
    spaces, no trailing dots."""
    s = strip_diacritics(text or "")
    s = _fix_mirrored_parens(s)
    s = re.sub(r"\s+", " ", s).strip().strip(".")
    return s


def _sanitize_filename(name: str) -> str:
    bad = re.compile(r"[/\\:*?\"<>|\x00-\x1f]")
    name = bad.sub(" ", name)
    name = re.sub(r"\s+", " ", name).strip().strip(".")
    if len(name) > 180:  # Drive / Windows filename limits
        stem, _, ext = name.rpartition(".")
        keep = 180 - len(ext) - 1
        name = stem[:keep].rstrip() + "." + ext
    return name


def _latin_digits(text: str) -> str:
    out = []
    for ch in text or "":
        if ch in _FA_DIGITS:
            out.append(str(_FA_DIGITS.index(ch)))
        elif ch in _AR_DIGITS:
            out.append(str(_AR_DIGITS.index(ch)))
        elif ch.isdigit():
            out.append(ch)
    return "".join(out)


def _digit_candidates(digit_str: str) -> set[int]:
    """Printed-page candidates for a TOC digit string: the number as read
    and with its digits reversed (InDesign extraction flips digit order
    on some lines)."""
    lat = _latin_digits(digit_str)
    if not lat:
        return set()
    out = set()
    for variant in (lat, lat[::-1]):
        try:
            value = int(variant)
        except ValueError:
            continue
        if value > 0:
            out.add(value)
    return out


# --------------------------------------------------------------------------
# table of contents
# --------------------------------------------------------------------------

_FASL_HEAD_RE = re.compile(r"^فصل\s+(\S+)(?:\s+(.*))?$")


def _fasl_token(text: str) -> tuple[str, str, str] | None:
    """Parse a «فصل ...» heading (normalized text).

    Returns (key, token, title): key is the canonical chapter number
    (latin digits, or the normalized ordinal word), token is the number
    as written, title is the trailing title ("" when the heading is a
    bare «فصل ۱»). Returns None when the text is not a فصل heading —
    e.g. «فصل» alone, or «فصل‌های کتاب» (ZWNJ becomes a space under
    _norm, so its token is not a number/ordinal).
    """
    m = _FASL_HEAD_RE.match(_norm(text))
    if not m:
        return None
    token, title = m.group(1), (m.group(2) or "").strip()
    lat = _latin_digits(token)
    if lat:
        key = lat
    elif _norm_ordinal(token) in _ORDINAL_SET:
        key = _norm_ordinal(token)
    else:
        return None
    return key, token, title


_CHAPTER_HEAD_RE = re.compile(r"^(فصل|درس|بخش)\s+(\S+)(?:\s+(.*))?$")


def chapter_kind_token(text: str) -> tuple[str, str, str, str] | None:
    """Parse a «فصل/درس/بخش X» heading (normalized text).

    Returns (kind, key, token, title) with the same token rules as
    _fasl_token (latin digits or a Persian ordinal word), or None when
    the text is not such a heading — e.g. «فصل‌های کتاب» or
    «درس‌هایی از زندگی». The Mini App TOC detector and the Word
    paginator share this one rule so a heading counts the same way
    everywhere.
    """
    m = _CHAPTER_HEAD_RE.match(_norm(text))
    if not m:
        return None
    kind, token, title = m.group(1), m.group(2), (m.group(3) or "").strip()
    lat = _latin_digits(token)
    if lat:
        key = lat
    elif _norm_ordinal(token) in _ORDINAL_SET:
        key = _norm_ordinal(token)
    else:
        return None
    return kind, key, token, title


_TOC_TITLES = {"فهرست", "فهرست مطالب", "فهرست کتاب"}


def _is_toc_title(text: str) -> bool:
    """A contents-page title: exactly «فهرست», «فهرست مطالب» or
    «فهرست کتاب» (any block type — Word books often set it as plain
    text, not a heading)."""
    return _norm(text) in _TOC_TITLES


def _find_toc_start(pages: list[dict]) -> int | None:
    """First page holding a contents-page title, or None."""
    for page in pages:
        for block in page.get("blocks", []):
            if _is_toc_title(block.get("text", "")):
                return page["page"]
    return None


def _parse_toc_line(line: str) -> dict | None:
    """One TOC line: «درس اوّل: همسایه‌ی ما ..... ۱۲» (the page number may
    sit before or after the dot leaders). Returns ordinal/title/digits."""
    m = re.match(r"\s*درس\s+(\S+)\s*[:：]?\s*(.+?)\s*$", line)
    if not m:
        return None
    ordinal_raw, rest = m.group(1), m.group(2)
    is_ordinal = _norm_ordinal(ordinal_raw) in _ORDINAL_SET
    is_number = bool(_latin_digits(ordinal_raw))
    if not (is_ordinal or is_number):
        return None
    runs = list(re.finditer(r"[۰-۹٠-٩0-9]+", rest))
    if not runs:
        return None
    last = runs[-1]
    title = re.sub(r"[.…\s]+$", "", rest[:last.start()]).strip()
    if len(title) < 2:
        return None
    return {"ordinal": ordinal_raw, "title": title,
            "digit_str": last.group(0)}


def _parse_toc_chapter_line(line: str) -> dict | None:
    """One TOC chapter line: «فصل اول: بهداشت فردی ..... ۱۲» (or a
    «بخش ...» line). The chapter itself is the entry — unlike a درس
    line, a bare «فصل ۱ ..... ۵» with no title still counts, its
    display title being «فصل ۱» itself."""
    m = re.match(r"\s*(فصل|بخش)\s+([^\s:：]+)\s*[:：]?\s*(.+?)\s*$", line)
    if not m:
        return None
    kind, token_raw, rest = m.group(1), m.group(2), m.group(3)
    is_ordinal = _norm_ordinal(token_raw) in _ORDINAL_SET
    is_number = bool(_latin_digits(token_raw))
    if not (is_ordinal or is_number):
        return None
    runs = list(re.finditer(r"[۰-۹٠-٩0-9]+", rest))
    if not runs:
        return None
    last = runs[-1]
    title = re.sub(r"[.…\s]+$", "", rest[:last.start()]).strip()
    return {"kind": kind, "token": token_raw, "title": title,
            "digit_str": last.group(0)}


def parse_toc_chapters(result: dict) -> tuple[list[dict], set[int]]:
    """Parse the book's «فهرست» for chapter lines («فصل/بخش X: title
    ..... N»).

    Returns (chapters, toc_pages). Each chapter: kind, token, title,
    digit_str, toc_page. Only lines whose token is a number or a
    Persian ordinal word count — «فصل‌های کتاب» does not.
    """
    pages = result.get("pages", [])
    toc_start = _find_toc_start(pages)
    if toc_start is None:
        return [], set()
    chapters: list[dict] = []
    toc_pages: set[int] = set()
    for page in pages:
        if page["page"] < toc_start:
            continue
        found_any = False
        for block in page.get("blocks", []):
            text = block.get("text", "")
            if not text:
                continue
            for line in text.split("\n"):
                entry = _parse_toc_chapter_line(line)
                if entry:
                    entry["toc_page"] = page["page"]
                    chapters.append(entry)
                    found_any = True
        if found_any:
            toc_pages.add(page["page"])
        elif page["page"] > toc_start:
            break  # the contents list ended
    return chapters, toc_pages


def parse_toc_lessons(result: dict) -> tuple[list[dict], set[int]]:
    """Parse the book's «فهرست» into ordered lessons.

    Returns (lessons, toc_pages). Each lesson: ordinal, title, fasl (the
    enclosing «فصل ...» heading, or ""), digit_str, toc_page.
    """
    pages = result.get("pages", [])
    toc_start = _find_toc_start(pages)
    if toc_start is None:
        return [], set()
    lessons: list[dict] = []
    toc_pages: set[int] = set()
    current_fasl = ""
    for page in pages:
        if page["page"] < toc_start:
            continue
        found_any = False
        for block in page.get("blocks", []):
            text = block.get("text", "")
            if not text:
                continue
            if block.get("type") == "heading":
                if _fasl_token(text):
                    current_fasl = _plain(text)
                    found_any = True
                    continue
            for line in text.split("\n"):
                entry = _parse_toc_line(line)
                if entry:
                    entry["fasl"] = current_fasl
                    entry["toc_page"] = page["page"]
                    lessons.append(entry)
                    found_any = True
        if found_any:
            toc_pages.add(page["page"])
        elif page["page"] > toc_start:
            break  # the contents list ended
    return lessons, toc_pages


# --------------------------------------------------------------------------
# body anchors + start-page assignment
# --------------------------------------------------------------------------

def find_body_anchors(result: dict, lessons: list[dict],
                      toc_pages: set[int]) -> dict[int, int]:
    """Map lesson index -> PDF page where its title appears as a heading
    (one heading, or two consecutive headings joined)."""
    norms = [_norm(lesson["title"]) for lesson in lessons]
    anchors: dict[int, int] = {}
    for page in result.get("pages", []):
        if page["page"] in toc_pages:
            continue
        headings = [b.get("text", "") for b in page.get("blocks", [])
                    if b.get("type") == "heading"]
        candidates = []
        for i, text in enumerate(headings):
            candidates.append(_norm(text))
            if i + 1 < len(headings):
                candidates.append(_norm(text + " " + headings[i + 1]))
        for li, title_norm in enumerate(norms):
            if li in anchors or not title_norm:
                continue
            for cand in candidates:
                if not cand:
                    continue
                if (cand == title_norm
                        or (len(title_norm) >= 8 and title_norm in cand)
                        or (len(cand) >= 8 and cand in title_norm)):
                    anchors[li] = page["page"]
                    break
    return anchors


def _greedy_assign(candidates: list[list[int]], anchors: dict[int, int],
                   offset: int, total_pages: int) -> list[int] | None:
    starts: list[int | None] = [None] * len(candidates)
    for li, pdf_page in anchors.items():
        if 0 <= li < len(candidates):
            starts[li] = pdf_page
    prev = 0
    for i in range(len(candidates)):
        if starts[i] is not None:
            if starts[i] <= prev or starts[i] > total_pages:
                return None
            prev = starts[i]
            continue
        nxt = next((starts[j] for j in range(i + 1, len(candidates))
                    if starts[j] is not None), None)
        pick = None
        for cand in sorted(c + offset for c in candidates[i]):
            if 1 <= cand <= total_pages and cand > prev \
                    and (nxt is None or cand < nxt):
                pick = cand
                break
        if pick is None:
            return None
        starts[i] = pick
        prev = pick
    return [int(s) for s in starts]  # type: ignore[list-item]


def assign_start_pages(lessons: list[dict], anchors: dict[int, int],
                       total_pages: int) -> tuple[list[int], int]:
    """Assign each lesson its PDF start page.

    The printed->PDF offset is derived from the body anchors (mode of the
    votes); each lesson's TOC digit string is tried as read and reversed.
    Falls back to no anchors, then raises a user-facing error.
    """
    candidates = []
    for lesson in lessons:
        cands = sorted(c for c in _digit_candidates(lesson["digit_str"])
                       if 1 <= c <= total_pages)
        candidates.append(cands)
    votes: Counter = Counter()
    for li, pdf_page in anchors.items():
        for cand in candidates[li]:
            votes[pdf_page - cand] += 1
    offsets = sorted(votes, key=lambda o: (-votes[o], abs(o)))
    if 0 not in offsets:
        offsets.append(0)
    for offset in offsets:
        starts = _greedy_assign(candidates, anchors, offset, total_pages)
        if starts is not None:
            return starts, offset
    for offset in offsets:
        starts = _greedy_assign(candidates, {}, offset, total_pages)
        if starts is not None:
            return starts, offset
    raise ExamBundleError(
        "صفحهٔ شروع فصل‌ها در کتاب پیدا نشد — فهرست کتاب خوانا نیست. "
        "فایل فصل‌ها را دستی بسازید یا کتاب دیگری بفرستید.")


# --------------------------------------------------------------------------
# chapter text + images
# --------------------------------------------------------------------------

def _render_page_text(page: dict) -> str:
    """Full.txt-style rendering of one page's blocks."""
    parts = [f"\n===== Page {page['page']} =====\n"]
    for block in page.get("blocks", []):
        kind = block.get("type")
        if kind in ("heading", "text"):
            if block.get("text"):
                parts.append(block["text"] + "\n")
        elif kind == "table":
            rows = block.get("rows") or []
            parts.append("\n".join(" | ".join(r) for r in rows) + "\n")
        elif kind == "image" and block.get("image_id"):
            parts.append(f"[image: {block['image_id']}]\n")
    return "".join(parts)


def _nearest_caption(result: dict, image: dict) -> str:
    """Short caption for an image: the nearest text on the same page."""
    page_no = image.get("page")
    for page in result.get("pages", []):
        if page["page"] != page_no:
            continue
        blocks = page.get("blocks", [])
        idx = next((i for i, b in enumerate(blocks)
                    if b.get("type") == "image"
                    and b.get("image_id") == image["id"]), None)
        order = list(range(idx - 1, -1, -1)) + list(range(idx + 1, len(blocks))) \
            if idx is not None else list(range(len(blocks)))
        for i in order:
            block = blocks[i]
            if block.get("type") in ("text", "heading") and block.get("text"):
                text = re.sub(r"\s+", " ", block["text"]).strip()
                return text[:120]
    return ""


def _chapter_filename(grade: str, subject: str, ordinal: str,
                      title: str) -> str:
    label = f"درس {_plain(ordinal)} {_plain(title)}"
    return _sanitize_filename(f"{grade} {subject} {label}.txt")


def _split_by_fasl(result: dict, grade: str, subject: str) -> list[dict]:
    """Fallback when the book has no usable contents list: split on «فصل»
    headings found in the body.

    Chapter starts are bare «فصل N» headings — and table cells holding
    one (some books set the chapter opener as a table, e.g. C405
    «ریاضی چهارم» whose «فصل ۴» lives in a table cell on p81). Titled
    «فصل N ...» headings (the contents page) only supply the chapter
    title for the matching number, never a start page; a titled فصل
    line in a plain text block counts for the title too (C405 lists
    «فصل ۵» as text, not a heading), provided its title is short.
    When no bare starts exist at all, titled فصل headings are used as
    starts instead (older books whose body headings carry their title).
    """
    titles: dict[str, str] = {}
    bare: list[tuple[int, str, str]] = []      # (page, key, token)
    titled: list[tuple[int, str, str, str]] = []  # (page, key, token, title)
    for page in result.get("pages", []):
        for block in page.get("blocks", []):
            btype = block.get("type")
            if btype == "heading":
                parsed = _fasl_token(block.get("text", ""))
                if not parsed:
                    continue
                key, token, title = parsed
                if title:
                    titles.setdefault(key, title)
                    titled.append((page["page"], key, token, title))
                else:
                    bare.append((page["page"], key, token))
            elif btype == "text":
                # Titled فصل lines on the contents page are sometimes
                # plain text, not headings (C405 «فصل ۵»). Short titles
                # only, so body sentences never qualify; earliest wins.
                first = (block.get("text", "") or "").split("\n")[0].strip()
                parsed = _fasl_token(first)
                if parsed and parsed[2] and len(parsed[2].split()) <= 6:
                    titles.setdefault(parsed[0], parsed[2])
            elif btype == "table":
                for row in block.get("rows") or []:
                    for cell in row:
                        first = (cell or "").split("\n")[0].strip()
                        parsed = _fasl_token(first)
                        if parsed and not parsed[2]:
                            bare.append((page["page"], parsed[0], parsed[1]))
    if len(bare) >= 2:
        starts: list[tuple[int, str, str, str]] = [
            (p, k, t, "") for (p, k, t) in bare]
    elif titled:
        starts = titled
    else:
        return []
    # dedupe by (page, key), keep page order
    seen: set[tuple[int, str]] = set()
    deduped: list[tuple[int, str, str, str]] = []
    for item in sorted(starts, key=lambda s: s[0]):
        if (item[0], item[1]) in seen:
            continue
        seen.add((item[0], item[1]))
        deduped.append(item)
    total = max((p["page"] for p in result.get("pages", [])), default=0)
    chapters = []
    for i, (start, key, token, own_title) in enumerate(deduped):
        end = deduped[i + 1][0] - 1 if i + 1 < len(deduped) else total
        if end < start:
            continue
        title = own_title or titles.get(key, "")
        label = _plain(f"فصل {token}" + (f" {title}" if title else ""))
        chapters.append({
            "index": len(chapters) + 1, "ordinal": "", "title": label,
            "fasl": label,
            "filename": _sanitize_filename(f"{grade} {subject} {label}.txt"),
            "start_page": start, "end_page": end,
        })
    return chapters


def split_into_chapters(result: dict, grade: str, subject: str) -> dict:
    """Split an extraction result into per-lesson chapters.

    Returns the bundle manifest (chapters with filenames/page ranges, plus
    the per-image manifest). Raises ExamBundleError with a Persian message
    when the book cannot be split.
    """
    grade = (grade or "").strip()
    subject = (subject or "").strip()
    if not grade or not subject:
        raise ExamBundleError(
            "برای ذخیره در آزمون‌ساز، پایه و درس را وارد کنید.")
    pages = result.get("pages", [])
    if not pages:
        raise ExamBundleError("این فایل صفحه‌ای برای تقسیم ندارد.")
    total_pages = max(p["page"] for p in pages)
    by_page = {p["page"]: p for p in pages}

    lessons, toc_pages = parse_toc_lessons(result)
    method = "toc"
    if len(lessons) >= 2:
        anchors = find_body_anchors(result, lessons, toc_pages)
        starts, offset = assign_start_pages(lessons, anchors, total_pages)
        raw_chapters = []
        for i, lesson in enumerate(lessons):
            start = starts[i]
            end = starts[i + 1] - 1 if i + 1 < len(starts) else total_pages
            raw_chapters.append({
                "index": i + 1,
                "ordinal": _plain(lesson["ordinal"]),
                "title": _plain(lesson["title"]),
                "fasl": lesson.get("fasl", ""),
                "filename": _chapter_filename(
                    grade, subject, lesson["ordinal"], lesson["title"]),
                "start_page": start, "end_page": end,
            })
        notes = [
            f"تقسیم بر اساس فهرست کتاب انجام شد "
            f"({len(lessons)} درس؛ اختلاف شمارهٔ صفحهٔ چاپی و PDF: "
            f"{offset:+d} صفحه).",
        ]
    else:
        raw_chapters = _split_by_fasl(result, grade, subject)
        method = "fasl"
        notes = ["فهرست کتاب خوانا نبود؛ تقسیم بر اساس سربرگ‌های «فصل» "
                 "در متن انجام شد."]
    if len(raw_chapters) < 2:
        raise ExamBundleError(
            "در این کتاب فصلی برای تقسیم پیدا نشد — فهرست کتاب خوانا نیست. "
            "فایل فصل‌ها را دستی بسازید یا کتاب دیگری بفرستید.")

    label_counts: Counter = Counter()
    for page in pages:
        for block in page.get("blocks", []):
            if block.get("overlay_on"):
                label_counts[block["overlay_on"]] += 1

    chapters = []
    for chapter in raw_chapters:
        start, end = chapter["start_page"], chapter["end_page"]
        text_parts = []
        words = 0
        for page_no in range(start, end + 1):
            page = by_page.get(page_no)
            if not page:
                continue
            text_parts.append(_render_page_text(page))
            for block in page.get("blocks", []):
                if block.get("type") in ("text", "heading"):
                    words += len((block.get("text") or "").split())
        chapter_images = [im for im in result.get("images", [])
                          if start <= (im.get("page") or 0) <= end]
        chapter["text"] = "".join(text_parts)
        chapter["words"] = words
        chapter["images"] = [im["id"] for im in chapter_images]
        chapters.append(chapter)

    images = []
    for chapter in chapters:
        for image in result.get("images", []):
            if image["id"] not in chapter["images"]:
                continue
            images.append({
                "id": image["id"],
                "filename": image["filename"],
                "page": image.get("page"),
                "chapter": chapter["filename"],
                "type": "chart" if image.get("source") == "vector"
                        else "figure",
                "caption": _nearest_caption(result, image),
                "labels": label_counts.get(image["id"], 0),
                "width": image.get("width"),
                "height": image.get("height"),
            })
    assigned = {im["id"] for im in images}
    unassigned = [im for im in result.get("images", [])
                  if im["id"] not in assigned]
    notes.append(
        "نام فایل هر فصل باید کلمه‌به‌کلمه با ستون «chapter» در نقشهٔ دروس "
        "(Curriculum_Map) یکی باشد؛ اگر نقشه به‌جای نام درس، نام فصل را دارد، "
        "نام فایل‌ها را پیش از بارگذاری همان‌طور عوض کنید.")
    return {
        "book": result.get("filename", ""),
        "grade": grade,
        "subject": subject,
        "method": method,
        "chapters": chapters,
        "images": images,
        "unassigned_images": len(unassigned),
        "notes": notes,
    }


# --------------------------------------------------------------------------
# bundle on disk
# --------------------------------------------------------------------------

README_FA = """بستهٔ فصل‌های کتاب برای آزمون‌ساز
================================

این بسته از کتاب «{book}» ساخته شده است: متن هر درس در یک فایل جدا
(با نام دقیق «پایه درس فصل»)، همراه تصاویر واقعی همان درس و یک فهرست
تصاویر (images-manifest.json). هیچ تصویری با هوش مصنوعی ساخته نشده است؛
همهٔ تصاویر، تصاویر واقعی خود کتاب هستند.

قدم‌های بعدی (دستی، در Google Drive):
۱) فایل‌های پوشهٔ chapters را در پوشهٔ «02_Extracted_Chapters» درایو بگذارید.
۲) فایل‌های پوشهٔ images را در پوشهٔ «03_QuestionImages» بگذارید و دسترسی
   آن پوشه را روی «هرکس با لینک می‌تواند ببیند» (Anyone with the link)
   بگذارید تا ربات بتواند عکس‌ها را برای دانش‌آموز بفرستد.
۳) نام فایل هر فصل را با ستون «chapter» در شیت Curriculum_Map مقابله کنید؛
   اگر نقشه به‌جای نام درس، نام فصل را دارد، نام فایل‌ها را همان‌طور عوض کنید.
۴) در Apps Script، همگام‌سازی نقشهٔ دروس (CurriculumSync) و بعد تولید سؤال
   (QuestionGenerator) را اجرا کنید؛ سؤال‌های تازه با وضعیت «در انتظار بازبینی»
   در بانک سؤال می‌نشینند و پس از تأیید انسانی فعال می‌شوند.

نکته: این بسته فقط ۲ ساعت روی سرور داک‌اکسترکتور می‌ماند؛ همین حالا دانلودش کنید.
"""

def build_exam_bundle(job_dir: Path, result: dict, grade: str,
                      subject: str) -> dict:
    """Write the exam bundle into a finished job folder.

    Writes exam/chapters/*.txt, exam/images-manifest.json,
    exam/README_FA.txt, exam-bundle.zip and exam-manifest.json.
    Returns the summary stored on the job (status "ready").
    """
    bundle = split_into_chapters(result, grade, subject)
    exam_dir = Path(job_dir) / "exam"
    chapters_dir = exam_dir / "chapters"
    chapters_dir.mkdir(parents=True, exist_ok=True)

    chapter_files = []
    for chapter in bundle["chapters"]:
        path = chapters_dir / chapter["filename"]
        # NOTE: the text stays in the manifest (do NOT pop it) — the Apps
        # Script exam maker pulls the chapter texts from the full manifest
        # (exam-manifest-full) instead of downloading the ZIP.
        path.write_text(chapter.get("text", ""), encoding="utf-8")
        chapter_files.append(chapter["filename"])

    manifest = {k: v for k, v in bundle.items()}
    (exam_dir / "images-manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    (exam_dir / "README_FA.txt").write_text(
        README_FA.format(book=bundle["book"]), encoding="utf-8")

    images_dir = Path(job_dir) / "images"
    missing_images = []
    zip_path = Path(job_dir) / "exam-bundle.zip"
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        for name in chapter_files:
            zf.write(chapters_dir / name, "chapters/" + name)
        for image in bundle["images"]:
            src = images_dir / image["filename"]
            if src.exists():
                zf.write(src, "images/" + image["filename"])
            else:
                missing_images.append(image["filename"])
        zf.write(exam_dir / "images-manifest.json", "images-manifest.json")
        zf.write(exam_dir / "README_FA.txt", "README_FA.txt")

    summary = {
        "status": "ready",
        "method": bundle["method"],
        "chapters": len(bundle["chapters"]),
        "chapter_files": chapter_files,
        "images": len(bundle["images"]),
        "missing_images": missing_images,
        "unassigned_images": bundle["unassigned_images"],
        "bundle": "exam-bundle.zip",
        "notes": bundle["notes"],
    }
    (Path(job_dir) / "exam-manifest.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    return summary

"""Concept candidates + chapter splitting (no AI — deterministic).

Chapters are the book's own «فصل ...» headings in the body (the table
of contents lists the same headings, so TOC pages are skipped). A book
without usable فصل headings is one unit. Candidates for concepts are
short headings (at most 8 words) and bold text inside a chapter; the AI
layer later picks the real concepts from these candidates and the
chapter text.

Matching normalizes spelling (diacritics stripped, ZWNJ -> space) so a
term matches even when the extraction dropped a ZWNJ; the original
spelling is always kept for display.
"""

from __future__ import annotations

import re

from app.exam_bundle import chapter_kind_token, strip_diacritics

__all__ = [
    "MAX_CHAPTERS",
    "MAX_CONCEPTS_PER_CHAPTER",
    "chapter_text",
    "extract_candidates",
    "normalize_term",
    "split_chapters",
]

MAX_CHAPTERS = 20
MAX_CONCEPTS_PER_CHAPTER = 12
MAX_CANDIDATES = 120


def normalize_term(text: str) -> str:
    """Loose comparison form: no diacritics, ZWNJ -> space, single spaces."""
    s = strip_diacritics(text or "")
    s = s.replace("\u200c", " ").replace("\u200d", "")
    s = re.sub(r"\s+", " ", s).strip()
    return s


_TOC_TITLES = {"فهرست", "فهرست مطالب", "فهرست کتاب"}


def _toc_pages(result: dict) -> set[int]:
    """Pages holding the book's «فهرست» (their فصل lines are the contents
    list, not chapter starts). The title may be a heading or plain
    text — Word books often set it as text."""
    pages = set()
    for page in result.get("pages", []):
        for block in page.get("blocks", []):
            if normalize_term(block.get("text", "")) in _TOC_TITLES:
                pages.add(page["page"])
    return pages


def _is_chapter_heading(text: str) -> bool:
    head = normalize_term(text)
    return head.startswith("فصل") and len(head) > 5


_NUMBERED_HEAD_RE = re.compile(
    r"^\s*([۰-۹٠-٩0-9]+)\s*[.\)\-–—]\s*(.+?)\s*$")


def _chapter_start(text: str, level: int | None) -> tuple[str, str, str] | None:
    """A chapter-start heading: (kind, key, title).

    Kinds are «فصل», «درس», «بخش» (number or Persian ordinal word);
    a numbered level-1 heading («۱. آشنایی ...») is the last resort.
    Returns None when the text is not a chapter start — e.g.
    «فصل‌های کتاب» or «درس‌هایی از زندگی».
    """
    parsed = chapter_kind_token(text)
    if parsed:
        kind, key, _token, _title = parsed
        return kind, key, (text or "").strip()
    if level is not None and level != 1:
        return None
    raw = strip_diacritics(text or "").replace("\u200c", " ")
    m = _NUMBERED_HEAD_RE.match(raw)
    if not m:
        return None
    num = _printed_page(m.group(1))
    title = m.group(2).strip()
    if num is None or num < 1 or len(title) < 2:
        return None
    return "شماره", str(num), (text or "").strip()


def _printed_page(digit_str: str) -> int | None:
    """The printed page number as the TOC itself writes it (Persian /
    Arabic digits -> Latin). The digit-reversal in ``assign_start_pages``
    is only for finding the PDF page — the printed number is read as-is."""
    lat = "".join(
        str("۰۱۲۳۴۵۶۷۸۹".index(ch)) if ch in "۰۱۲۳۴۵۶۷۸۹"
        else str("٠١٢٣٤٥٦٧٨٩".index(ch)) if ch in "٠١٢٣٤٥٦٧٨٩"
        else ch if ch.isdigit() else ""
        for ch in (digit_str or ""))
    try:
        value = int(lat)
    except ValueError:
        return None
    return value if value > 0 else None


def _chapters_from_toc(result: dict) -> list[dict]:
    """Chapters from the book's contents list: lessons grouped by their
    enclosing «فصل ...» (the exam bundle's proven TOC machinery)."""
    from app.exam_bundle import (
        ExamBundleError,
        assign_start_pages,
        find_body_anchors,
        parse_toc_lessons,
    )

    pages = result.get("pages", [])
    total_pages = max(p["page"] for p in pages)
    lessons, toc_pages = parse_toc_lessons(result)
    if len(lessons) < 2:
        return []
    anchors = find_body_anchors(result, lessons, toc_pages)
    starts, _offset = assign_start_pages(lessons, anchors, total_pages)
    chapters: list[dict] = []
    current: dict | None = None
    for i, lesson in enumerate(lessons):
        fasl = (lesson.get("fasl") or "").strip()
        if current is None or (fasl and fasl != current["title"]):
            if current is not None:
                current["end_page"] = starts[i] - 1
            # Printed page from the TOC digit itself (the digit-reversal
            # in assign_start_pages only finds the PDF page).
            current = {"index": len(chapters) + 1,
                       "title": fasl or "مقدمه",
                       "start_page": starts[i],
                       "end_page": total_pages,
                       "printed_page": _printed_page(lesson.get("digit_str", "")),
                       "source": "toc-lessons"}
            chapters.append(current)
        elif not current["title"] or current["title"] == "مقدمه":
            if fasl:
                current["title"] = fasl
    return chapters


def _chapters_from_toc_chapter_lines(result: dict) -> list[dict]:
    """Chapters from the book's contents list when it lists chapters
    («فصل/بخش X: title ..... N») instead of lessons.

    Start pages come from the printed numbers plus body anchors (the
    exam bundle's proven offset machinery). The path is only trusted
    when body anchors confirm at least half the lines — without
    anchors the printed numbers are guesswork against the reader's
    logical pages, so it yields nothing rather than a wrong TOC."""
    from app.exam_bundle import (
        assign_start_pages,
        find_body_anchors,
        parse_toc_chapters,
    )

    pages = result.get("pages", [])
    total_pages = max(p["page"] for p in pages)
    lines, toc_pages = parse_toc_chapters(result)
    if len(lines) < 2:
        return []
    pseudo = []
    for line in lines:
        title = (line.get("title") or "").strip()
        pseudo.append({
            "title": title or f"{line['kind']} {line['token']}",
            "digit_str": line.get("digit_str", ""),
        })
    anchors = find_body_anchors(result, pseudo, toc_pages)
    if len(anchors) < (len(lines) + 1) // 2:
        return []
    try:
        starts, _offset = assign_start_pages(pseudo, anchors, total_pages)
    except Exception:  # noqa: BLE001 - unassignable printed numbers
        return []
    chapters: list[dict] = []
    for i, line in enumerate(lines):
        title = (line.get("title") or "").strip()
        display = f"{line['kind']} {line['token']}"
        if title:
            display += f": {title}"
        chapters.append({"index": len(chapters) + 1, "title": display,
                         "start_page": starts[i],
                         "end_page": (starts[i + 1] - 1
                                      if i + 1 < len(starts) else total_pages),
                         "printed_page": _printed_page(line.get("digit_str", "")),
                         "source": "toc-chapters"})
    return chapters


def _starts_to_chapters(starts: list, last: int, source: str) -> list[dict]:
    chapters = []
    for i, (start, _kind, _key, title) in enumerate(starts[:MAX_CHAPTERS]):
        end = (starts[i + 1][0] - 1 if i + 1 < len(starts) else last)
        if end < start:
            continue
        chapters.append({"index": len(chapters) + 1, "title": title,
                         "start_page": start, "end_page": end,
                         "printed_page": None, "source": source})
    return chapters


def _sequential_numbered(starts: list) -> list:
    """Keep a strictly increasing numbered sequence starting at 1
    («۱. ...» «۲. ...» ...); a gap or a start above 1 breaks it, so a
    stray numbered list can never become a TOC."""
    kept = []
    expect = 1
    for entry in starts:
        try:
            num = int(entry[2])
        except (TypeError, ValueError):
            continue
        if num != expect:
            continue
        kept.append(entry)
        expect += 1
    return kept


def _chapters_from_body(result: dict, toc_pages: set[int]) -> list[dict]:
    """Fallback: chapter headings found in the body (TOC pages and
    same-title repeats skipped).

    Kind priority: «فصل» first; when the book has no فصل headings,
    «درس», then «بخش», then numbered level-1 headings («۱. ...»).
    A kind only counts with at least 2 headings — a single heading is
    kept only when no other kind has any (the old single-chapter
    behaviour for concept generation). Bold short text lines that read
    like a chapter heading also count (Word files that never used a
    Heading style)."""
    pages = result.get("pages", [])
    last = max(p["page"] for p in pages)
    by_kind: dict[str, list] = {"فصل": [], "درس": [], "بخش": [], "شماره": []}
    seen: dict[str, set] = {k: set() for k in by_kind}
    for page in pages:
        if page["page"] in toc_pages:
            continue
        for block in page.get("blocks", []):
            kind_type = block.get("type")
            text = block.get("text", "")
            if not text:
                continue
            parsed = None
            if kind_type == "heading":
                parsed = _chapter_start(text, block.get("level"))
            elif kind_type == "text" and (block.get("style") or {}).get("bold"):
                # safety net: a bold short line that reads like a
                # chapter heading (Word files without Heading styles)
                if len(text.split()) <= 12:
                    parsed = _chapter_start(text, None)
            if not parsed:
                continue
            kind, key, title = parsed
            norm = normalize_term(text)
            if norm in seen[kind]:
                continue
            if by_kind[kind] and by_kind[kind][-1][0] == page["page"]:
                continue
            seen[kind].add(norm)
            by_kind[kind].append((page["page"], kind, key, title))
    for kind in ("فصل", "درس", "بخش", "شماره"):
        starts = by_kind[kind]
        if kind == "شماره":
            starts = _sequential_numbered(starts)
        if len(starts) >= 2:
            return _starts_to_chapters(starts, last, source=f"body-{kind}")
    for kind in ("فصل", "درس", "بخش", "شماره"):
        starts = by_kind[kind]
        if kind == "شماره":
            starts = _sequential_numbered(starts)
        if starts:
            return _starts_to_chapters(starts, last, source=f"body-{kind}")
    return []


def split_chapters(result: dict) -> list[dict]:
    """Split an extraction into chapters.

    Each chapter: {index, title, start_page, end_page, printed_page,
    source}. Chapters come from the contents list (lessons grouped by
    فصل, or chapter lines when the contents list names chapters); when
    the book has no usable contents list, from chapter headings in the
    body («فصل», then «درس», then «بخش», then numbered headings); without
    any, the whole book is one chapter. At most MAX_CHAPTERS (the rest
    stay without concepts)."""
    pages = result.get("pages", [])
    if not pages:
        return []
    first = min(p["page"] for p in pages)
    last = max(p["page"] for p in pages)
    try:
        chapters = _chapters_from_toc(result)
    except Exception:  # noqa: BLE001 - TOC machinery may raise ExamBundleError
        chapters = []
    if chapters:
        return chapters
    try:
        chapters = _chapters_from_toc_chapter_lines(result)
    except Exception:  # noqa: BLE001 - same TOC machinery
        chapters = []
    if chapters:
        return chapters
    toc = _toc_pages(result)
    chapters = _chapters_from_body(result, toc)
    if chapters:
        return chapters
    return [{"index": 1,
             "title": (result.get("filename") or "کتاب").strip(),
             "start_page": first, "end_page": last,
             "printed_page": None, "source": "single"}]


def chapter_text(result: dict, chapter: dict) -> str:
    """A chapter's full text with ``===== Page N =====`` markers (the
    same shape as full.txt, so the model can report first-mention pages)."""
    by_page = {p["page"]: p for p in result.get("pages", [])}
    parts: list[str] = []
    for page_no in range(chapter["start_page"], chapter["end_page"] + 1):
        page = by_page.get(page_no)
        if not page:
            continue
        parts.append(f"\n===== Page {page_no} =====\n")
        for block in page.get("blocks", []):
            kind = block.get("type")
            if kind in ("heading", "text"):
                if block.get("text"):
                    parts.append(block["text"] + "\n")
            elif kind == "table":
                rows = block.get("rows") or []
                parts.append("\n".join(" | ".join(r) for r in rows) + "\n")
    return "".join(parts)


def chapter_page_texts(result: dict, chapter: dict) -> dict[int, str]:
    """Per-page plain text of a chapter (headings + text + table rows).

    Used for translation input; images are not text and stay out."""
    by_page = {p["page"]: p for p in result.get("pages", [])}
    out: dict[int, str] = {}
    for page_no in range(chapter["start_page"], chapter["end_page"] + 1):
        page = by_page.get(page_no)
        if not page:
            continue
        parts: list[str] = []
        for block in page.get("blocks", []):
            kind = block.get("type")
            if kind in ("heading", "text"):
                if block.get("text"):
                    parts.append(block["text"])
            elif kind == "table":
                for row in block.get("rows") or []:
                    parts.append(" | ".join(row))
        if parts:
            out[page_no] = "\n".join(parts)
    return out


def extract_candidates(result: dict, chapter: dict) -> list[str]:
    """Concept candidates of one chapter: short headings (<= 8 words) +
    bold text, deduplicated by normalized spelling, original spelling
    kept. Chapter headings and «فهرست» are not candidates."""
    by_page = {p["page"]: p for p in result.get("pages", [])}
    seen: set[str] = set()
    candidates: list[str] = []

    def add(term: str) -> None:
        term = (term or "").strip()
        if not term or len(term.split()) > 8 or len(term) < 2:
            return
        # a candidate must hold a real word (map numbers like «)۳( )۲(»
        # and bare «درس» headings are not concepts)
        if not re.search(r"[آ-یa-zA-Z]", term):
            return
        norm = normalize_term(term)
        if not norm or norm in seen or norm == "درس":
            return
        if _is_chapter_heading(term) or norm == "فهرست":
            return
        seen.add(norm)
        candidates.append(term)

    for page_no in range(chapter["start_page"], chapter["end_page"] + 1):
        page = by_page.get(page_no)
        if not page:
            continue
        for block in page.get("blocks", []):
            kind = block.get("type")
            if kind not in ("heading", "text"):
                continue
            style = block.get("style") or {}
            if kind == "heading":
                add(block.get("text", ""))
            lines = block.get("lines")
            if lines:
                for line in lines:
                    if (line.get("style") or {}).get("bold"):
                        add(line.get("text", ""))
            elif style.get("bold"):
                # Bold paragraphs open with a bold sub-title on their
                # first line («گردش در محلّه»، «مسجد محلّه‌ی ما»); that
                # first line is the candidate, not the whole paragraph.
                add((block.get("text", "") or "").split("\n")[0])
        if len(candidates) >= MAX_CANDIDATES:
            break
    return candidates[:MAX_CANDIDATES]

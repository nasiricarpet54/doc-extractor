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

from app.exam_bundle import strip_diacritics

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


def _toc_pages(result: dict) -> set[int]:
    """Pages holding the book's «فهرست» (their فصل lines are the contents
    list, not chapter starts)."""
    pages = set()
    for page in result.get("pages", []):
        for block in page.get("blocks", []):
            if (block.get("type") == "heading"
                    and normalize_term(block.get("text", "")) == "فهرست"):
                pages.add(page["page"])
    return pages


def _is_chapter_heading(text: str) -> bool:
    head = normalize_term(text)
    return head.startswith("فصل") and len(head) > 5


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
                       "printed_page": _printed_page(lesson.get("digit_str", ""))}
            chapters.append(current)
        elif not current["title"] or current["title"] == "مقدمه":
            if fasl:
                current["title"] = fasl
    return chapters


def _chapters_from_body(result: dict, toc_pages: set[int]) -> list[dict]:
    """Fallback: «فصل ...» headings found in the body (TOC pages and
    same-title repeats skipped)."""
    pages = result.get("pages", [])
    last = max(p["page"] for p in pages)
    starts: list[tuple[int, str]] = []
    seen_titles: set[str] = set()
    for page in pages:
        if page["page"] in toc_pages:
            continue
        for block in page.get("blocks", []):
            if block.get("type") != "heading":
                continue
            text = block.get("text", "")
            if not text or not _is_chapter_heading(text):
                continue
            norm = normalize_term(text)
            if norm in seen_titles:
                continue
            if starts and starts[-1][0] == page["page"]:
                continue
            seen_titles.add(norm)
            starts.append((page["page"], text.strip()))
    chapters = []
    for i, (start, title) in enumerate(starts[:MAX_CHAPTERS]):
        end = (starts[i + 1][0] - 1 if i + 1 < len(starts) else last)
        if end < start:
            continue
        chapters.append({"index": len(chapters) + 1, "title": title,
                         "start_page": start, "end_page": end,
                         "printed_page": None})
    return chapters


def split_chapters(result: dict) -> list[dict]:
    """Split an extraction into chapters.

    Each chapter: {index, title, start_page, end_page}. Chapters come
    from the contents list (lessons grouped by فصل); when the book has
    no usable contents list, from «فصل ...» body headings; without any,
    the whole book is one chapter. At most MAX_CHAPTERS (the rest stay
    without concepts)."""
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
    toc = _toc_pages(result)
    chapters = _chapters_from_body(result, toc)
    if chapters:
        return chapters
    return [{"index": 1,
             "title": (result.get("filename") or "کتاب").strip(),
             "start_page": first, "end_page": last,
             "printed_page": None}]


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

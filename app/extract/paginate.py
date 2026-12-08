"""Logical pagination for Word / TXT / MD extractions (Mini App Phase 2.1).

A reader page must match the book's own pages as closely as possible:
PDF keeps its real pages and EPUB keeps one page per spine document,
but DOCX / TXT / MD arrive as a single page. This module splits the
flat block list into logical pages, block-level only — a block is never
split mid-text; tables and images stay whole on one page.

Split rules, in order:
  (a) an explicit Word page break (``w:br type="page"`` or
      ``w:pageBreakBefore``) — the extractor marks the block with
      ``page_break_before=True``;
  (b) a chapter boundary — a level-1 chapter heading («فصل/درس/بخش X»
      with a number or Persian ordinal, or a numbered heading
      «۱. ...») starts a new page, unless the current page holds
      nothing but the book title (so «title + فصل ۱» stay together on
      page 1);
  (c) a character budget of ~2800 chars per page (the same scale as the
      QuestionGenerator chunks in ``app.exam_questions``) — when the
      next block would push the page over budget and the page already
      has content, the block opens a new page.

Every block keeps its ``page`` number; images keep theirs too (the
caller re-assigns image ``page`` from the page its block lands on).
"""

from __future__ import annotations

import re

from app.exam_bundle import chapter_kind_token

PAGE_CHAR_BUDGET = 2800

_NUMBERED_START_RE = re.compile(r"^\s*[۰-۹٠-٩0-9]+\s*[.\)\-–—]\s*\S+")


def _is_chapter_start(block: dict) -> bool:
    """A level-1 chapter heading (level missing counts as level 1 —
    plain-text extractors do not always set one): «فصل/درس/بخش X»
    with a number or Persian ordinal, or a numbered heading
    («۱. ...»). The same rule as the TOC detector in
    ``app.concepts`` so a heading counts the same way everywhere."""
    if block.get("type") != "heading":
        return False
    level = block.get("level")
    if level is not None and level != 1:
        return False
    text = (block.get("text") or "").strip()
    if not text or len(text) <= 5:
        return False
    if chapter_kind_token(text):
        return True
    return bool(_NUMBERED_START_RE.match(text))


def _block_chars(block: dict) -> int:
    kind = block.get("type")
    if kind in ("heading", "text", "code"):
        return len(block.get("text") or "")
    if kind == "table":
        return sum(len(c or "") for row in block.get("rows") or []
                   for c in row)
    return 0


def _page_has_content(blocks: list[dict]) -> bool:
    """Real content (not just the book title): text, a table, an image,
    a code listing, or an earlier chapter heading."""
    for b in blocks:
        if b.get("type") in ("text", "table", "image", "code"):
            return True
        if _is_chapter_start(b):
            return True
    return False


def paginate_blocks(blocks: list[dict],
                    budget: int = PAGE_CHAR_BUDGET) -> list[dict]:
    """Split a flat block list into ``[{page, blocks}]`` pages.

    The input blocks are not mutated (a shallow copy is paginated);
    each output block carries its ``page`` number.
    """
    pages: list[dict] = []
    cur: list[dict] = []
    cur_chars = 0

    def flush():
        nonlocal cur, cur_chars
        if cur:
            pages.append({"page": len(pages) + 1, "blocks": cur})
        cur = []
        cur_chars = 0

    for block in blocks:
        block = dict(block)
        new_page = False
        if block.get("page_break_before") and cur:
            new_page = True
        elif _is_chapter_start(block) and _page_has_content(cur):
            new_page = True
        elif cur and cur_chars + _block_chars(block) > budget:
            new_page = True
        if new_page:
            flush()
        block["page"] = len(pages) + 1
        cur.append(block)
        cur_chars += _block_chars(block)
    flush()
    if not pages:
        pages = [{"page": 1, "blocks": []}]
    return pages

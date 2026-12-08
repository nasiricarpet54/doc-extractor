"""Search index for the Mini App book reader (Phase 2.2, deterministic).

Builds, from an extraction result, the data the reader search needs:

  {"pages": [{"page": N, "text": "..."}], "index": {"word": [pages...]}}

* ``text`` is the page's plain text (headings + text + table rows), kept
  in the book's own spelling — snippets are cut from it.
* ``index`` maps a *normalized* word to the sorted pages it appears
  on. Normalization is the same rule the Mini App Worker applies to
  the query (see ``normalizeFa`` in the Worker): Arabic ي/ك -> Persian
  ی/ک, Arabic diacritics (tashkeel) stripped, ZWNJ -> space, ZWJ
  removed, punctuation -> space, single spaces. A word is kept when
  it holds at least 2 letters/digits.

The index is built at extraction time (Python has no CPU budget to
worry about) and rides along in ``extracted.json``; the Worker stores
it as ``content/{slug}/search.json`` and serves snippets from it.
"""

from __future__ import annotations

import re

from app.exam_bundle import strip_diacritics

__all__ = [
    "MAX_INDEX_PAGES",
    "MAX_INDEX_WORDS",
    "build_search_index",
    "normalize_search_text",
    "page_plain_text",
    "tokenize_search_text",
]

MAX_INDEX_PAGES = 500
MAX_INDEX_WORDS = 20000

_ARABIC_TO_PERSIAN = str.maketrans({"ي": "ی", "ى": "ی", "ك": "ک", "ة": "ه"})

# Punctuation / symbols that separate words (kept in sync with the
# Worker's normalizeFa — a word never spans one of these). Persian and
# Arabic digits count as word characters, like Latin digits.
_PUNCT_RE = re.compile(r"[^آ-یa-zA-Z0-9۰-۹٠-٩]+", re.UNICODE)
_WS_RE = re.compile(r"\s+")


def normalize_search_text(text: str) -> str:
    """Search comparison form: Persian letters, no diacritics, ZWNJ ->
    space, single spaces. 1:1 except diacritics (which are dropped)
    and ZWNJ (which becomes a space)."""
    s = strip_diacritics(text or "")
    s = s.translate(_ARABIC_TO_PERSIAN)
    s = s.replace("\u200c", " ").replace("\u200d", "")
    s = _WS_RE.sub(" ", s).strip()
    return s


def tokenize_search_text(text: str) -> list[str]:
    """Normalized words of a text: at least 2 letters/digits each."""
    norm = normalize_search_text(text)
    if not norm:
        return []
    words: list[str] = []
    for w in _PUNCT_RE.split(norm):
        if len(w) >= 2:
            words.append(w)
    return words


def page_plain_text(page: dict) -> str:
    """One page's plain text (headings + text + table rows), in the
    book's own spelling, blocks in order."""
    parts: list[str] = []
    for block in page.get("blocks", []):
        kind = block.get("type")
        if kind in ("heading", "text"):
            if block.get("text"):
                parts.append(block["text"])
        elif kind == "table":
            for row in block.get("rows") or []:
                parts.append(" | ".join(c or "" for c in row))
    return "\n".join(parts)


def build_search_index(result: dict) -> dict:
    """Build {"pages": [...], "index": {...}} for an extraction result.

    Never raises on a malformed result — a book with no text simply
    yields empty pages and an empty index."""
    pages_out: list[dict] = []
    index: dict[str, list[int]] = {}
    pages = (result or {}).get("pages", []) or []
    for page in pages[:MAX_INDEX_PAGES]:
        try:
            n = int(page.get("page"))
        except (TypeError, ValueError):
            continue
        text = page_plain_text(page)
        pages_out.append({"page": n, "text": text})
        seen: set[str] = set()
        for word in tokenize_search_text(text):
            if word in seen:
                continue
            seen.add(word)
            if word not in index:
                if len(index) >= MAX_INDEX_WORDS:
                    continue
                index[word] = []
            index[word].append(n)
    return {"pages": pages_out, "index": index}

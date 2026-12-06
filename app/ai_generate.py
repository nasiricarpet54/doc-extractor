"""AI generation for the interactive book: concept popups + translation.

Both run per chapter, at extraction time, through the provider layer.
Nothing here ever raises into the extraction flow: a failed chapter
simply stays without concepts (or without translation for its pages)
and the book renders exactly like today's plain book.

Concepts
--------
One call per chapter: the chapter text + candidate terms go in; at most
12 concepts come out, each with a simple explanation (<= 3 sentences),
exactly one everyday example, the page of first mention, and up to 2
related concepts. Every item is validated on the server before it is
kept: the term must appear verbatim (normalized) in the chapter text,
the explanation must be short, the page must be inside the chapter,
related concepts must exist in the same chapter.

Translation
-----------
One call per chapter: the chapter's per-page texts go in as JSON; the
same pages come back translated. Pages missing from the output fall
back to the original text, so the translated view is never half-empty.
"""

from __future__ import annotations

import json
import logging
import re

from app.ai_provider import AIProviderError, Provider, complete
from app.concepts import (
    MAX_CONCEPTS_PER_CHAPTER,
    chapter_page_texts,
    chapter_text,
    extract_candidates,
    normalize_term,
)

logger = logging.getLogger("doc_extractor_ai")

__all__ = ["generate_concepts", "parse_json_response", "translate_book"]

LANG_NAMES = {"fa": "فارسی", "en": "English", "ar": "العربية"}

CONCEPT_SYSTEM = (
    "تو یک معلّم هستی که به دانش‌آموزان کمک می‌کند متن کتاب درسی را "
    "بفهمند. فقط و فقط از متن همین فصل استفاده کن؛ هیچ واقعیتی را از "
    "بیرون متن اضافه نکن."
)

TRANSLATE_SYSTEM = (
    "تو یک مترجم دقیق هستی. متن را وفادارانه و کامل ترجمه کن؛ چیزی اضافه "
    "یا کم نکن، چیزی را خلاصه نکن، و ساختار صفحه‌ها را حفظ کن."
)


def parse_json_response(text: str):
    """Parse a model reply as JSON, tolerating ```json fences."""
    if not text:
        return None
    cleaned = text.strip()
    match = re.search(r"```(?:json)?\s*(.*?)\s*```", cleaned, re.S)
    if match:
        cleaned = match.group(1)
    try:
        return json.loads(cleaned)
    except (json.JSONDecodeError, ValueError):
        return None


def _sentence_count(text: str) -> int:
    return len(re.findall(r"[.!؟…]+", text or ""))


def _concept_prompt(book_title: str, chapter: dict, text: str,
                    candidates: list[str]) -> str:
    cand = "، ".join(candidates) if candidates else "—"
    return (
        f"متن زیر، متن کامل یک فصل از کتاب «{book_title}» است.\n"
        "از میان نامزدهای زیر و متن فصل، مهم‌ترین مفاهیم را انتخاب کن "
        f"(حداکثر {MAX_CONCEPTS_PER_CHAPTER} مورد).\n"
        "برای هر مفهوم، به زبان فارسی بسیار ساده (در حد یک دانش‌آموز) بنویس:\n"
        "- توضیح: حداکثر ۳ جملهٔ کوتاه که بگوید این مفهوم چیست.\n"
        "- مثال: دقیقاً یک مثال عملی از زندگی روزمره.\n"
        f"متن فصل:\n«{text}»\n"
        f"نامزدها: {cand}\n"
        "خروجی فقط JSON باشد، بدون هیچ متن دیگری:\n"
        '[{"term": "نقشه", "explanation": "...", "example": "...", '
        '"page": 24, "related": ["راهنمای نقشه"]}]\n'
        "قوانین:\n"
        "- term باید عیناً (با همان نیم‌فاصله) در متن فصل آمده باشد.\n"
        "- page شمارهٔ صفحه‌ای است که مفهوم برای اولین بار در آن معرفی شده است.\n"
        "- related حداکثر ۲ مفهوم دیگر از همین فصل است (می‌تواند خالی باشد).\n"
        "- اگر از چیزی مطمئن نیستی، آن مفهوم را نیاور."
    )


def _validate_concepts(items, chapter: dict, chapter_norm: str,
                       seen_terms: set[str]) -> list[dict]:
    """Keep only valid concept items; returns normalized dicts."""
    if not isinstance(items, list):
        return []
    kept: list[dict] = []
    terms_here: set[str] = set()
    for item in items:
        if not isinstance(item, dict):
            continue
        term = str(item.get("term") or "").strip()
        explanation = str(item.get("explanation") or "").strip()
        example = str(item.get("example") or "").strip()
        page = item.get("page")
        if not term or not explanation or not example:
            continue
        norm = normalize_term(term)
        if not norm or norm in seen_terms or norm in terms_here:
            continue
        if norm not in chapter_norm:
            continue  # term must appear verbatim in the chapter text
        if _sentence_count(explanation) > 3 or len(explanation) > 600:
            continue
        if not isinstance(page, int) or not (
                chapter["start_page"] <= page <= chapter["end_page"]):
            continue
        related = item.get("related") or []
        if not isinstance(related, list):
            related = []
        related = [str(r).strip() for r in related[:2] if str(r).strip()]
        terms_here.add(norm)
        kept.append({"term": term, "explanation": explanation,
                     "example": example, "page": page,
                     "related_terms": related})
        if len(kept) >= MAX_CONCEPTS_PER_CHAPTER:
            break
    return kept


def generate_concepts(provider: Provider | None, result: dict,
                      chapters: list[dict]) -> dict:
    """Generate concept popups for the book.

    Returns {"concepts": {id: {term, page, explanation, example,
    related: [ids], chapter}}, "by_chapter": [{title, start_page,
    concept_ids}]}. Empty (no concepts) when there is no provider or
    every call fails — the book then renders plain."""
    out = {"concepts": {}, "by_chapter": []}
    if provider is None or not chapters:
        return out
    book_title = (result.get("filename") or "کتاب").strip()
    seen_terms: set[str] = set()
    counter = 0
    for chapter in chapters:
        text = chapter_text(result, chapter)
        if not text.strip():
            continue
        candidates = extract_candidates(result, chapter)
        prompt = _concept_prompt(book_title, chapter, text, candidates)
        try:
            raw = complete(provider, CONCEPT_SYSTEM, prompt)
        except AIProviderError as exc:
            logger.warning("concepts: chapter %s failed: %s",
                           chapter["index"], exc)
            continue
        items = parse_json_response(raw)
        kept = _validate_concepts(items, chapter, normalize_term(text),
                                  seen_terms)
        if not kept:
            continue
        # resolve related terms to ids within this chapter
        term_to_id = {}
        for item in kept:
            counter += 1
            concept_id = f"c{counter}"
            term_to_id[normalize_term(item["term"])] = concept_id
        chapter_ids = []
        for item in kept:
            concept_id = term_to_id[normalize_term(item["term"])]
            related_ids = [term_to_id[normalize_term(r)]
                           for r in item["related_terms"]
                           if normalize_term(r) in term_to_id]
            out["concepts"][concept_id] = {
                "term": item["term"], "page": item["page"],
                "explanation": item["explanation"],
                "example": item["example"],
                "related": related_ids[:2],
                "chapter": chapter["title"],
            }
            seen_terms.add(normalize_term(item["term"]))
            chapter_ids.append(concept_id)
        out["by_chapter"].append({
            "title": chapter["title"],
            "start_page": chapter["start_page"],
            "concept_ids": chapter_ids,
        })
        logger.info("concepts: chapter %s (%s): %d concepts",
                    chapter["index"], chapter["title"], len(chapter_ids))
    return out


def _translate_prompt(target_name: str, pages: dict[int, str]) -> str:
    payload = [{"page": page, "text": text}
               for page, text in sorted(pages.items())]
    return (
        f"متن زیر را به زبان {target_name} ترجمه کن. ترجمه باید دقیق و "
        "کامل باشد؛ هیچ جمله‌ای را حذف یا اضافه نکن و ترتیب صفحه‌ها را "
        "حفظ کن.\n"
        "خروجی فقط JSON باشد، بدون هیچ متن دیگری:\n"
        '{"pages": [{"page": 23, "text": "..."}, ...]}\n'
        "متن:\n" + json.dumps(payload, ensure_ascii=False)
    )


def translate_book(provider: Provider | None, result: dict,
                   chapters: list[dict],
                   target_lang: str) -> dict:
    """Translate the book's text, per chapter.

    Returns {"lang": target_lang, "pages": {page_no: translated_text}}.
    Pages missing from a chapter's output keep the original text, so
    the translated view is never half-empty. Empty when there is no
    provider, the language is unknown, or every call fails."""
    out: dict = {"lang": target_lang, "pages": {}}
    if provider is None or target_lang not in LANG_NAMES or not chapters:
        return out
    target_name = LANG_NAMES[target_lang]
    for chapter in chapters:
        pages = chapter_page_texts(result, chapter)
        if not pages:
            continue
        prompt = _translate_prompt(target_name, pages)
        try:
            raw = complete(provider, TRANSLATE_SYSTEM, prompt)
        except AIProviderError as exc:
            logger.warning("translate: chapter %s failed: %s",
                           chapter["index"], exc)
            continue
        parsed = parse_json_response(raw)
        translated: dict[int, str] = {}
        if isinstance(parsed, dict):
            for item in parsed.get("pages") or []:
                if not isinstance(item, dict):
                    continue
                page = item.get("page")
                text = str(item.get("text") or "").strip()
                if isinstance(page, int) and page in pages and text:
                    translated[page] = text
        for page, original in pages.items():
            out["pages"][page] = translated.get(page, original)
        logger.info("translate: chapter %s (%s): %d/%d pages translated",
                    chapter["index"], chapter["title"], len(translated),
                    len(pages))
    return out

"""AI generation for the interactive book: concept popups, chapter key
points + important sentences, and translation.

All three run per chapter, at extraction time, through the provider
layer. Nothing here ever raises into the extraction flow: a failed
chapter simply stays without its AI extras and the book renders
exactly like today's plain book (the Mini App falls back to
deterministic sentences from the book text for key points, and to no
keywords when concepts are missing).

Key points
----------
One call per chapter: at most 8 short bullets + at most 5 important
sentences quoted verbatim from the chapter text. Every item is
validated on the server before it is kept: a key point is kept only
when at least half of its content words appear in the chapter text,
and an important sentence only when it appears verbatim (normalized)
in the chapter text, with its page located from the chapter's pages.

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
import time

from app.ai_provider import (AIProviderError, Provider, complete,
                             complete_with_fallback)
from app.concepts import (
    MAX_CONCEPTS_PER_CHAPTER,
    chapter_page_texts,
    chapter_text,
    extract_candidates,
    normalize_term,
)

logger = logging.getLogger("doc_extractor_ai")

__all__ = ["generate_concepts", "generate_key_points", "parse_json_response",
           "translate_book"]

MAX_KEY_POINTS_PER_CHAPTER = 8
MAX_IMPORTANT_SENTENCES_PER_CHAPTER = 5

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


def _call_ai(provider_or_list, system: str, user: str,
             timeout: float = 120.0) -> str:
    """One chat call through a single Provider or a provider list.

    A list goes through :func:`complete_with_fallback` (tries each
    provider in order); a single Provider goes through
    :func:`complete`. ``complete`` stays module-level so tests can
    stub it, as they already do. ``timeout`` bounds one attempt
    (the interactive phase passes a shorter one so a slow free
    model cannot eat the whole job budget on a single chapter)."""
    if isinstance(provider_or_list, list):
        text, _ = complete_with_fallback(provider_or_list, system, user,
                                         timeout=timeout)
        return text
    return complete(provider_or_list, system, user, timeout=timeout)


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


def generate_concepts(provider: Provider | list[Provider] | None,
                      result: dict,
                      chapters: list[dict],
                      deadline: float | None = None,
                      call_timeout: float = 60.0) -> dict:
    """Generate concept popups for the book.

    ``provider`` is one Provider or a list of Providers (tried in
    order). Returns {"concepts": {id: {term, page, explanation, example,
    related: [ids], chapter}}, "by_chapter": [{title, start_page,
    concept_ids}]}. Empty (no concepts) when there is no provider or
    every call fails — the book then renders plain.

    ``deadline`` (``time.monotonic()``) bounds the whole phase: when
    it passes, no NEW chapter call starts and the chapters done so
    far are returned — a slow provider can delay the book, never
    block it forever. ``call_timeout`` bounds one AI attempt."""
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
        if deadline is not None and time.monotonic() > deadline:
            logger.warning("concepts: time budget exceeded, stopping "
                           "after chapter %s", chapter["index"])
            break
        try:
            raw = _call_ai(provider, CONCEPT_SYSTEM, prompt,
                           timeout=call_timeout)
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


def _key_points_prompt(book_title: str, chapter: dict, text: str) -> str:
    return (
        f"متن زیر، متن کامل یک فصل از کتاب «{book_title}» است.\n"
        "مهم‌ترین نکات این فصل را برای مطالعه و مرور بنویس (حداکثر "
        f"{MAX_KEY_POINTS_PER_CHAPTER} نکته).\n"
        "همچنین مهم‌ترین جمله‌های متن را عیناً نقل کن (حداکثر "
        f"{MAX_IMPORTANT_SENTENCES_PER_CHAPTER} جمله) — این جمله‌ها در کتاب "
        "هایلایت می‌شوند.\n"
        f"متن فصل:\n«{text}»\n"
        "خروجی فقط JSON باشد، بدون هیچ متن دیگری:\n"
        '{"key_points": ["نکتهٔ اول...", "..."], '
        '"important_sentences": ["جملهٔ عین متن...", "..."]}\n'
        "قوانین:\n"
        "- هر نکته فقط از همین متن باشد؛ هیچ واقعیتی از بیرون متن اضافه نکن.\n"
        "- هر نکته حداکثر ۲ جملهٔ کوتاه باشد.\n"
        "- important_sentences باید عیناً (با همان نیم‌فاصله و نقطه‌گذاری) "
        "از متن فصل نقل شده باشد؛ جمله‌ای که در متن نیست نیاور.\n"
        "- اگر نکتهٔ مهمی در متن نیست، key_points را خالی بگذار؛ چیزی نساز."
    )


def _content_words(text: str) -> list[str]:
    """Normalized content words (length >= 2) for the grounding check."""
    return re.findall(r"[آ-یa-zA-Z0-9۰-۹٠-٩]{2,}", normalize_term(text))


def _validate_key_points(parsed, chapter_norm: str, chapter_words: set[str],
                         page_norms: dict[int, str]) -> dict:
    """Keep only grounded key points + verbatim important sentences.

    A key point is kept when at least half of its content words appear
    in the chapter text (catches invented facts); an important sentence
    is kept only when it appears verbatim in the chapter text, and its
    page is the first page holding it."""
    if not isinstance(parsed, dict):
        return {"points": [], "important_sentences": []}
    points: list[str] = []
    seen: set[str] = set()
    for item in (parsed.get("key_points") or [])[:MAX_KEY_POINTS_PER_CHAPTER]:
        if not isinstance(item, str):
            continue
        point = item.strip()
        if not point or len(point) > 400 or _sentence_count(point) > 2:
            continue
        norm = normalize_term(point)
        if not norm or norm in seen:
            continue
        words = _content_words(point)
        if len(words) < 2:
            continue
        if sum(1 for w in words if w in chapter_words) * 2 < len(words):
            continue
        seen.add(norm)
        points.append(point)
    sentences: list[dict] = []
    seen_s: set[str] = set()
    for item in (parsed.get("important_sentences") or [])[:MAX_IMPORTANT_SENTENCES_PER_CHAPTER]:
        if not isinstance(item, str):
            continue
        sentence = item.strip()
        if not sentence or len(sentence) > 220:
            continue
        norm = normalize_term(sentence)
        if not norm or norm in seen_s:
            continue
        if norm not in chapter_norm:
            continue  # must be quoted verbatim from the chapter
        page = None
        for pno, ptext in sorted(page_norms.items()):
            if norm in ptext:
                page = pno
                break
        seen_s.add(norm)
        sentences.append({"sentence": sentence, "page": page})
    return {"points": points, "important_sentences": sentences}


def generate_key_points(provider: Provider | list[Provider] | None,
                        result: dict,
                        chapters: list[dict],
                        deadline: float | None = None,
                        call_timeout: float = 60.0) -> dict:
    """Key points + important sentences per chapter (one AI call each).

    ``provider`` is one Provider or a list of Providers (tried in
    order). Returns {"chapters": [{chapter, start_page, end_page,
    points: [], important_sentences: [{sentence, page}]}]}. Empty when
    there is no provider or every call fails — the caller falls back to
    deterministic sentences from the book text (verbatim, never
    invented).

    ``deadline`` (``time.monotonic()``) bounds the whole phase: when
    it passes, no NEW chapter call starts and the chapters done so
    far are returned. ``call_timeout`` bounds one AI attempt."""
    out = {"chapters": []}
    if provider is None or not chapters:
        return out
    book_title = (result.get("filename") or "کتاب").strip()
    for chapter in chapters:
        text = chapter_text(result, chapter)
        if not text.strip():
            continue
        chapter_norm = normalize_term(text)
        chapter_words = set(_content_words(text))
        page_norms = {p: normalize_term(t)
                      for p, t in chapter_page_texts(result, chapter).items()}
        prompt = _key_points_prompt(book_title, chapter, text)
        if deadline is not None and time.monotonic() > deadline:
            logger.warning("key points: time budget exceeded, stopping "
                           "after chapter %s", chapter["index"])
            break
        try:
            raw = _call_ai(provider, CONCEPT_SYSTEM, prompt,
                           timeout=call_timeout)
        except AIProviderError as exc:
            logger.warning("key points: chapter %s failed: %s",
                           chapter["index"], exc)
            continue
        parsed = parse_json_response(raw)
        kept = _validate_key_points(parsed, chapter_norm, chapter_words,
                                    page_norms)
        if not kept["points"] and not kept["important_sentences"]:
            continue
        out["chapters"].append({
            "chapter": chapter["title"],
            "start_page": chapter["start_page"],
            "end_page": chapter["end_page"],
            "points": kept["points"],
            "important_sentences": kept["important_sentences"],
        })
        logger.info("key points: chapter %s (%s): %d points, %d sentences",
                    chapter["index"], chapter["title"],
                    len(kept["points"]), len(kept["important_sentences"]))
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


def translate_book(provider: Provider | list[Provider] | None,
                   result: dict,
                   chapters: list[dict],
                   target_lang: str,
                   deadline: float | None = None,
                   call_timeout: float = 60.0) -> dict:
    """Translate the book's text, per chapter.

    ``provider`` is one Provider or a list of Providers (tried in
    order). Returns {"lang": target_lang, "pages": {page_no:
    translated_text}}. Pages missing from a chapter's output keep the
    original text, so the translated view is never half-empty. Empty
    when there is no provider, the language is unknown, or every call
    fails."""
    out: dict = {"lang": target_lang, "pages": {}}
    if provider is None or target_lang not in LANG_NAMES or not chapters:
        return out
    target_name = LANG_NAMES[target_lang]
    for chapter in chapters:
        pages = chapter_page_texts(result, chapter)
        if not pages:
            continue
        prompt = _translate_prompt(target_name, pages)
        if deadline is not None and time.monotonic() > deadline:
            logger.warning("translate: time budget exceeded, stopping "
                           "after chapter %s", chapter["index"])
            break
        try:
            raw = _call_ai(provider, TRANSLATE_SYSTEM, prompt,
                           timeout=call_timeout)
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

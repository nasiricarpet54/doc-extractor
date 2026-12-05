"""Shared helpers and output schema for document extraction.

Output JSON schema (v1):
{
  "filename": str, "filetype": "pdf|docx|epub|html|txt|md",
  "pages": [{"page": int, "blocks": [Block]}],
  "images": [{"id", "filename", "page", "width", "height", "format", "original"}],
  "stats": {"pages": int, "words": int, "images": int, "tables": int}
}
Block:
  {"type": "text"|"heading"|"table"|"image", "page": int,
   "text": str,                 # text / heading
   "level": int,                # heading only
   "rows": [[str, ...]],        # table only
   "image_id": str,             # image only
   "src": str,                  # image only, external URL when not extracted
   "bbox": [x0, y0, x1, y1],    # PDF points, when known
   "lang": "fa"|"en"|"mixed",   # when known
   "ocr": true}                # OCR'd blocks only

Pagination is strict: every block lives under exactly one page, pages are in
order, nothing is merged across pages — the data must be able to rebuild the
book page by page.
"""

from __future__ import annotations

import re
import unicodedata

ARABIC_SCRIPT = re.compile(r"[\u0600-\u06FF\u0750-\u077F\u08A0-\u08FF\uFB50-\uFDFF\uFE70-\uFEFF]")
# Arabic LETTERS only (no digits: U+0660-0669 and U+06F0-06F9 are excluded):
# used to decide which tokens to reverse when inverting visual order —
# digit runs stay in their own order.
ARABIC_LETTER = re.compile(r"[\u0621-\u064A\u066E-\u06D3\u06D5\u06EE-\u06EF"
                            r"\u06FA-\u06FC\u06FF"
                            r"\u0750-\u077F\u08A0-\u08FF\uFB50-\uFDFF\uFE70-\uFEFF]")
# Arabic presentation forms — their presence in raw extracted text is the
# signature of visual-order (reshaped) text, e.g. from naive PDF writers.
PRESENTATION_FORMS = re.compile(r"[\uFB50-\uFDFF\uFE70-\uFEFF]")
TATWEEL = "\u0640"

# Arabic letters that Persian writes with Persian codepoints.
_AR_MAP = str.maketrans({
    "\u064A": "\u06CC",  # Arabic Yeh ي -> Persian Yeh ی
    "\u0643": "\u06A9",  # Arabic Kaf ك -> Persian Kaf ک
    "\u0629": "\u0647",  # Teh Marbuta ة -> Heh ه
})


def detect_lang(text: str) -> str:
    """Rough per-block language tag: fa if Arabic-script chars dominate."""
    if not text:
        return "en"
    fa_chars = len(ARABIC_SCRIPT.findall(text))
    latin_chars = len(re.findall(r"[A-Za-z]", text))
    if fa_chars and fa_chars >= latin_chars:
        return "fa"
    if fa_chars and latin_chars:
        return "mixed"
    return "en"


def count_words(text: str) -> int:
    return len(text.split())


def clean_text(text: str) -> str:
    """Collapse whitespace, drop control chars, keep the content intact.

    Note: zero-width non-joiner (U+200C) and joiner (U+200D) are format
    characters (category Cf) but essential in Persian — they are kept.
    """
    keep = {"\n", "\t", "\u200c", "\u200d"}
    text = "".join(ch for ch in text if unicodedata.category(ch)[0] != "C" or ch in keep)
    text = re.sub(r"[ \t]+", " ", text)
    return text.strip()


def _visual_char(ch: str) -> str:
    """Map one raw character to base letter(s) in VISUAL order.

    NFKC alone is wrong here: it decomposes the lam-alef ligature U+FEFC
    to lam+alef (logical order), but the surrounding visual string is in
    visual order — reversing after NFKC then yields 'سالم' for 'سلام'.
    So ligatures are expanded in visual order (alef before lam), and the
    Allah ligature is expanded as heh-lam-lam-alef (visual order).
    Single-letter presentation forms map to their base letter (as NFKC).
    """
    o = ord(ch)
    if 0xFEF5 <= o <= 0xFEFC:  # lam-alef ligatures, all shapes
        return "\u0627\u0644"  # alef + lam (visual order)
    if o == 0xFDF2:  # ARABIC LIGATURE ALLAH ISOLATED FORM
        return "\u0647\u0644\u0644\u0627"  # heh + lam + lam + alef
    if 0xFE70 <= o <= 0xFEFF or 0xFB50 <= o <= 0xFDFF:
        return unicodedata.normalize("NFKC", ch)
    return ch


# Chars that bidi mirroring swaps in visual order; after inverting a
# visual-order RTL line back to logical order, swap them back.
_MIRROR = str.maketrans({"(": ")", ")": "(", "[": "]", "]": "[",
                         "{": "}", "}": "{", "«": "»", "»": "«",
                         "‹": "›", "›": "‹"})


def _defix_visual_line(line: str) -> str:
    """Invert a visual-order (reshaped) Persian line back to logical order.

    The line must already be mapped with _visual_char (presentation forms
    expanded in visual order). Then: reverse the token order, and reverse
    the characters of every token that contains Arabic-script letters.
    Latin/digit tokens keep their internal order.
    """
    tokens = [t for t in line.split(" ") if t != ""]
    out = []
    for tok in reversed(tokens):
        if ARABIC_LETTER.search(tok):
            out.append(tok[::-1])
        else:
            out.append(tok)
    return " ".join(out)


def normalize_persian_text(text: str, fix_visual: bool = False) -> str:
    """Normalize extracted Persian to clean logical-order Unicode.

    - Visual path (fix_visual=True): expand presentation forms in visual
      order first, then invert the line back to logical order.
    - Then always: NFKC, remove tatweel (kashida U+0640), map Arabic
      Yeh/Kaf/Teh-Marbuta to their Persian forms.
    """
    if not text:
        return text
    if fix_visual:
        text = "".join(_visual_char(c) for c in text)
        text = "\n".join(_defix_visual_line(ln) for ln in text.split("\n"))
    text = unicodedata.normalize("NFKC", text)
    text = text.replace(TATWEEL, "")
    text = text.translate(_AR_MAP)
    return text


def visual_line_to_logical(visual: str) -> str:
    """Invert one visual-order (left-to-right glyph order) RTL line to
    logical order. The input must be the glyphs in visual order (e.g. built
    from character bboxes, or a reshaped string). Presentation forms are
    expanded in visual order first, then token order and Arabic-token
    characters are reversed, mirrored brackets/quotes are swapped back,
    and trailing standalone sentence punctuation is reattached."""
    if not visual:
        return visual
    text = "".join(_visual_char(c) for c in visual)
    logical = _defix_visual_line(text)
    logical = logical.translate(_MIRROR)
    logical = logical.replace("« ", "«").replace(" »", "»")
    logical = re.sub(r" ([.؟!،؛:])$", r"\1", logical)
    return logical


def visual_to_logical(text: str) -> str:
    """Invert visual-order Persian lines to logical order.

    Tesseract (and pdfminer) emit Persian in visual order: words reversed
    and each word's characters reversed, in standard codepoints (no
    presentation forms to trigger fix_visual_lines). Apply the inversion
    only to lines that contain Arabic letters; Latin/digit lines pass
    through untouched.
    """
    if not text:
        return text
    out = []
    for ln in text.split("\n"):
        if ARABIC_LETTER.search(ln):
            out.append(_defix_visual_line(ln))
        else:
            out.append(ln)
    return "\n".join(out)


def fix_visual_lines(text: str) -> str:
    """Apply visual-order inversion only to lines that show the signature
    (presentation forms in the raw text). Call on RAW text, before NFKC."""
    if not text:
        return text
    out_lines = []
    for ln in text.split("\n"):
        if PRESENTATION_FORMS.search(ln):
            ln = normalize_persian_text(ln, fix_visual=True)
        else:
            ln = normalize_persian_text(ln, fix_visual=False)
        out_lines.append(ln)
    return "\n".join(out_lines)


def normalize_text(text: str) -> str:
    """Light normalization for already-logical text (DOCX/EPUB/HTML/OCR):
    NFKC + tatweel strip + Yeh/Kaf mapping. Never reverses order."""
    return normalize_persian_text(text, fix_visual=False)

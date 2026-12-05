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
   "ocr": true,                 # OCR'd blocks only
   "style": Style,              # text / heading blocks
   "lines": [Line]}             # text blocks only, when lines vary in style
                                 # (then it holds ALL lines of the block)

Style (per block; per line when it varies):
  {"font_size": float|None,     # pt
   "bold": bool, "italic": bool,
   "color": "#rrggbb"|None,
   "align": "right"|"left"|"center"|"justify",
   "line_height": float|None,   # multiple of font size
   "space_before": float,       # pt
   "space_after": float}        # pt
Line: {"text": str, "bbox": [x0, y0, x1, y1],
       "style": {"font_size", "bold", "italic", "color", "align"}}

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


# ---------------------------------------------------------------- styles

ALIGNMENTS = ("right", "left", "center", "justify")


def make_style(font_size=None, bold=False, italic=False, color=None,
               align="left", line_height=None, space_before=0.0,
               space_after=0.0) -> dict:
    """Build a Style dict (see the schema above)."""
    return {
        "font_size": (round(float(font_size), 1) if font_size else None),
        "bold": bool(bold),
        "italic": bool(italic),
        "color": color,
        "align": align if align in ALIGNMENTS else "left",
        "line_height": (round(float(line_height), 2) if line_height else None),
        "space_before": round(float(space_before or 0), 1),
        "space_after": round(float(space_after or 0), 1),
    }


def rgb_int_to_hex(color) -> str | None:
    """PyMuPDF span color (sRGB int) -> '#rrggbb'; None for black/absent."""
    if color is None:
        return None
    try:
        c = int(color)
    except (TypeError, ValueError):
        return None
    if c == 0:
        return None  # black is the default; omit it
    return f"#{c & 0xFFFFFF:06x}"


def detect_align(x0: float, x1: float, col_x0: float, col_x1: float,
                 tol: float | None = None) -> str:
    """Detect one line's alignment from its bbox against the text column.

    - spans the full column width -> "justify"
    - symmetric margins -> "center"
    - hugs the right edge -> "right" (the RTL default), left edge -> "left"
    - otherwise the nearer edge wins.
    """
    col_w = max(1.0, col_x1 - col_x0)
    if tol is None:
        tol = max(6.0, 0.05 * col_w)
    w = x1 - x0
    left_gap = x0 - col_x0
    right_gap = col_x1 - x1
    if w >= col_w - tol:
        return "justify"
    if abs(left_gap - right_gap) <= tol and left_gap > tol:
        return "center"
    if right_gap <= tol:
        return "right"
    if left_gap <= tol:
        return "left"
    return "right" if right_gap < left_gap else "left"


def paragraph_align(line_aligns: list[str]) -> str:
    """Paragraph alignment from its lines' alignments.

    A multi-line paragraph whose lines (except the last, which is usually
    short) all span the full column is justified. Otherwise the most
    common line alignment wins (ties -> the first line's).
    """
    if not line_aligns:
        return "left"
    if len(line_aligns) == 1:
        return line_aligns[0]
    if all(a == "justify" for a in line_aligns[:-1]):
        return "justify"
    counts: dict[str, int] = {}
    for a in line_aligns:
        counts[a] = counts.get(a, 0) + 1
    best = max(counts, key=lambda a: (counts[a], -line_aligns.index(a)))
    return best

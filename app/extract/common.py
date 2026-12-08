"""Shared helpers and output schema for document extraction.

Output JSON schema (v1):
{
  "filename": str, "filetype": "pdf|docx|epub|html|txt|md",
  "pages": [{"page": int, "blocks": [Block]}],
  "images": [{"id", "filename", "page", "width", "height", "format", "original"}],
  "stats": {"pages": int, "words": int, "images": int, "tables": int}
}
Block:
  {"type": "text"|"heading"|"table"|"image"|"code", "page": int,
   "text": str,                 # text / heading / code (code text is RAW:
                                 # indentation preserved, no normalization)
   "language": str,            # code only, when known ("python", ...)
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


# Superscripts/subscripts NFKC would decompose (² -> 2): protect them
# across the NFKC call in normalize_persian_text (private-use stand-ins).
_SUPER_SUB_CHARS = "⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻⁼⁽⁾₀₁₂₃₄₅₆₇₈₉₊₋₌₍₎"
_SUPER_SUB_PROTECT = {c: chr(0xE000 + i)
                      for i, c in enumerate(_SUPER_SUB_CHARS)}
_SUPER_SUB_RESTORE = {v: k for k, v in _SUPER_SUB_PROTECT.items()}


def normalize_persian_text(text: str, fix_visual: bool = False) -> str:
    """Normalize extracted Persian to clean logical-order Unicode.

    - Visual path (fix_visual=True): expand presentation forms in visual
      order first, then invert the line back to logical order.
    - Then always: NFKC, remove tatweel (kashida U+0640), map Arabic
      Yeh/Kaf/Teh-Marbuta to their Persian forms.
    - Hair space (U+200A) and zero-width space (U+200B) BETWEEN two
      Arabic letters are the font's way of writing a ZWNJ (InDesign PDFs
      store the نیم‌فاصله glyph under those codepoints): convert them to
      U+200C BEFORE NFKC, because NFKC would turn them into a plain
      space and split the word («می‌کنید» -> «می کنید»).
    """
    if not text:
        return text
    if fix_visual:
        text = "".join(_visual_char(c) for c in text)
        text = "\n".join(_defix_visual_line(ln) for ln in text.split("\n"))
    text = _joiner_spaces_to_zwnj(text)
    # NFKC decomposes superscripts/subscripts (² -> 2, ₀ -> 0): protect
    # them in private-use codepoints across the NFKC call and restore
    # them after, so a real exponent survives normalization.
    protected = "".join(_SUPER_SUB_PROTECT.get(c, c) for c in text)
    protected = unicodedata.normalize("NFKC", protected)
    text = "".join(_SUPER_SUB_RESTORE.get(c, c) for c in protected)
    text = text.replace(TATWEEL, "")
    text = text.translate(_AR_MAP)
    return text


# U+200A hair space, U+200B zero-width space, U+2009 thin space — when
# they sit between two Arabic-script letters they are a ZWNJ, not a space.
_JOINER_SPACE = re.compile(
    r"(?<=[\u0621-\u064A\u066E-\u06D3\u06D5\u06EE-\u06EF\u06FA-\u06FC\u06FF"
    r"\u0750-\u077F\u08A0-\u08FF])[\u200a\u200b\u2009]"
    r"(?=[\u0621-\u064A\u066E-\u06D3\u06D5\u06EE-\u06EF\u06FA-\u06FC\u06FF"
    r"\u0750-\u077F\u08A0-\u08FF])")


def _joiner_spaces_to_zwnj(text: str) -> str:
    """Hair/thin/zero-width spaces between two Arabic letters -> ZWNJ."""
    return _JOINER_SPACE.sub("\u200c", text)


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


# ---------------------------------------------------------------- code blocks
# A code listing is a distinct block type: its text is RAW (indentation
# preserved, no whitespace collapsing, no digit/math normalization), so
# the reader can offer it for copying while normal text stays protected.

MONO_FONT_TOKENS = (
    "mono", "courier", "consolas", "menlo", "monaco", "cmtt",
    "typewriter", "lucida console", "source code", "fira code",
    "cascadia", "inconsolata", "anonymous pro", "hack",
)


def is_mono_font(name: str | None) -> bool:
    """True when a font name is a monospace/code font.

    Matches on the family name (case-insensitive substrings): any name
    containing 'mono', plus the well-known code families (Courier,
    Consolas, Menlo, Monaco, CMTT, ...). A bare 'code' in the name is
    NOT enough — a symbol font such as 'Code2000' is not a code font."""
    if not name:
        return False
    n = name.strip().lower()
    return any(tok in n for tok in MONO_FONT_TOKENS)


# ---------------------------------------------------------------- digits
# Language-dependent digit rule (per text block):
#   Persian/Arabic blocks -> Persian digits (۰۱۲۳۴۵۶۷۸۹)
#   Latin blocks         -> Latin digits (0123456789)
# Arabic-Indic digits (٠-٩) are normalized to the block's digits too.
# URLs, file names and identifiers/codes always keep Latin digits.

_LATIN_DIGITS = "0123456789"
_PERSIAN_DIGITS = "۰۱۲۳۴۵۶۷۸۹"
_ARABIC_DIGITS = "٠١٢٣٤٥٦٧٨٩"
_TO_FA_DIGITS = str.maketrans(_LATIN_DIGITS + _ARABIC_DIGITS,
                              _PERSIAN_DIGITS + _PERSIAN_DIGITS)
_TO_LATIN_DIGITS = str.maketrans(_PERSIAN_DIGITS + _ARABIC_DIGITS,
                                 _LATIN_DIGITS + _LATIN_DIGITS)
_DIGITS_RE = re.compile(r"[0-9۰-۹٠-٩]")
_URLISH_TOKEN = re.compile(
    r"(?i)(?:https?://|www\.|[\w.\-]+\.(?:pdf|docx?|epub|html?|txt|md|zip|jpe?g|png|gif|webp))")


def _token_digit_lang(token: str, block_lang: str) -> str:
    """Which digits a token gets: 'fa' or 'en'.

    Tokens with Arabic-script letters -> Persian digits; tokens with
    Latin letters (words, identifiers, URLs, file names) -> Latin
    digits; digits-only tokens follow the block's language.
    """
    if _URLISH_TOKEN.search(token):
        return "en"
    if ARABIC_LETTER.search(token):
        return "fa"
    if re.search(r"[A-Za-z]", token):
        return "en"
    return block_lang


def normalize_digits(text: str, lang: str = "fa") -> str:
    """Normalize digits in one block/line per the language-dependent rule.

    lang is "fa" (Persian/Arabic), "en" (Latin) or "mixed" (dominant
    script wins; digits-only tokens follow the dominant script).
    """
    if not text or not _DIGITS_RE.search(text):
        return text
    if lang == "mixed":
        n_fa = len(ARABIC_LETTER.findall(text))
        n_lat = len(re.findall(r"[A-Za-z]", text))
        lang = "fa" if n_fa >= n_lat else "en"
    out: list[str] = []
    for tok in re.split(r"(\s+)", text):
        if not tok or tok.isspace() or not _DIGITS_RE.search(tok):
            out.append(tok)
            continue
        table = _TO_FA_DIGITS if _token_digit_lang(tok, lang) == "fa" \
            else _TO_LATIN_DIGITS
        out.append(tok.translate(table))
    return "".join(out)


# ---------------------------------------------------------------- math operators
# Formulas must be written exactly: × for multiplication, − for minus,
# ÷ for division, = for equals — never *, -, /.

def normalize_math_operators(text: str) -> str:
    """Replace ASCII operators with the correct math symbols, but only
    where they really are operators (between numbers).

    - '*' between numbers -> '×' (spacing preserved).
    - '/' between numbers -> '÷', but only for a genuine division: a
      slash inside a multi-slash token (a date like 1402/03/05) is left
      alone, and a single-digit/single-digit fraction (3/4) keeps '/'.
    - '-' between numbers -> '−' (U+2212), but not inside a date-like
      token (a 4-digit year, or a chain of dashes).
    A superscript/subscript digit (², ₀) counts as a digit here, so
    '2²*3' becomes '2² × 3' even before digit normalization runs.
    """
    if not text:
        return text
    # digits in every script, including superscripts/subscripts
    dc = "0-9۰-۹٠-٩⁰¹²³⁴⁵⁶⁷⁸⁹₀₁₂₃₄₅₆₇₈₉"
    d = f"[{dc}]"
    text = re.sub(rf"({d})(\s*)\*(\s*)({d}|\()", r"\1\2×\3\4", text)
    text = re.sub(rf"({d})(\s*)-(\s*)({d})",
                  lambda m: (m.group(1) + m.group(2) + "−" + m.group(3)
                             + m.group(4))
                  if len(m.group(1)) <= 3 and len(m.group(4)) <= 3
                  and _date_chain_guard(text, m) else m.group(0), text)

    def _slash_token(m: re.Match) -> str:
        tok = m.group(0)
        if tok.count("/") != 1:
            return tok
        mm = re.fullmatch(rf"({d}+)(\s*)/(\s*)({d}+)", tok)
        if not mm:
            return tok
        if len(mm.group(1)) <= 1 and len(mm.group(4)) <= 1:
            return tok
        return f"{mm.group(1)}{mm.group(2)}÷{mm.group(3)}{mm.group(4)}"

    text = re.sub(rf"{d}[{dc}\s/]*{d}", _slash_token, text)
    return text


def _date_chain_guard(text: str, m: re.Match) -> bool:
    """True unless this '-' sits inside a date-like token (2026-12-05).

    Only the whitespace-delimited token holding the match is examined:
    a lone '-' token («5 - 2») is a subtraction, a token with two or
    more dashes («2026-12-05») is a date.
    """
    start, end = m.span()
    left = text.rfind(" ", 0, start)
    right = text.find(" ", end)
    token = text[left + 1:right if right != -1 else len(text)]
    return token.count("-") <= 1


# superscripts / subscripts (raised or lowered digits stay inline)
_SUPER_MAP = str.maketrans("0123456789+-=()", "⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻⁼⁽⁾")
_SUB_MAP = str.maketrans("0123456789+-=()", "₀₁₂₃₄₅₆₇₈₉₊₋₌₍₎")


def to_superscript(text: str) -> str:
    return text.translate(_SUPER_MAP)


def to_subscript(text: str) -> str:
    return text.translate(_SUB_MAP)


# ---------------------------------------------------------------- ZWNJ repair
# The PDF's own ZWNJ glyphs (and hair spaces) are fixed at the source by
# _joiner_spaces_to_zwnj + the joiner-aware line rebuild. What remains are
# words the typesetter split with a REAL space; restore the ZWNJ only for
# unambiguous Persian affixes — never guess on other words.

_ZWNJ = "\u200c"
_AR_LETTER = (r"[\u0621-\u064A\u066E-\u06D3\u06D5\u06EE-\u06EF\u06FA-\u06FC"
              r"\u06FF\u0750-\u077F\u08A0-\u08FF]")
_SUFFIXES = ("ها|های|هایی|هاست|ترین|ام|ات|اش|مان|تان|شان|ایم|اید|اند")
_RE_PREFIX = re.compile(rf"(?<![{_AR_LETTER[1:-1]}])(می|نمی)\s+(?={_AR_LETTER})")
_RE_SUFFIX = re.compile(
    rf"({_AR_LETTER})\s+({_SUFFIXES})(?=[\s،؛:؟!.»\"'\)\]\n]|$)")
_RE_EZAFE = re.compile(rf"({_AR_LETTER})\s+ی(?=[\s،؛:؟!.»\"'\)\]\n]|$)")


def repair_persian_zwnj(text: str) -> str:
    """Restore ZWNJ for unambiguous Persian affixes split by a space.

    - verb prefixes: «می شود» -> «می‌شود», «نمی خواهم» -> «نمی‌خواهم»
    - plural/possessive suffixes: «کتاب ها» -> «کتاب‌ها»,
      «خانه های» -> «خانه‌های», «بزرگ ترین» -> «بزرگ‌ترین»
    - ezafe ی: «خانه ی» -> «خانه‌ی»
    «تر» is deliberately NOT joined (it is also the word for 'wet').
    """
    if not text:
        return text
    text = _RE_PREFIX.sub(rf"\1{_ZWNJ}", text)
    text = _RE_SUFFIX.sub(rf"\1{_ZWNJ}\2", text)
    text = _RE_EZAFE.sub(rf"\1{_ZWNJ}ی", text)
    return text


# ---------------------------------------------------------------- alignment
# Language-dependent alignment (per text block):
#   Persian/Arabic -> justified (multi-line) or right (single line)
#   Latin         -> justified (multi-line) or left (single line)
# Center is kept wherever the original is centered.

def fix_align_for_lang(align: str, lang: str, multiline: bool) -> str:
    """Override a detected alignment by the block's language.

    A Persian block detected as 'left' is never left; a Latin block
    detected as 'right' is never right. Multi-line paragraphs prefer
    justified; single lines and headings use the side alignment.
    """
    if align == "center":
        return "center"
    if lang == "fa":
        return "justify" if multiline else "right"
    return "justify" if multiline else "left"


def fix_align_side_only(align: str, lang: str) -> str:
    """Side-only override (for per-line styles inside a paragraph):
    never left for Persian, never right for Latin; center kept."""
    if align == "center":
        return "center"
    if lang == "fa":
        return "right" if align == "left" else align
    return "left" if align == "right" else align


# ---------------------------------------------------------------- garbage / branding
# Scanner-app branding and watermark text must not appear as content.

_BRAND_RES = (
    re.compile(r"camscanner", re.I),
    re.compile(r"cam\s*scanner", re.I),
    re.compile(r"scanned\s+with", re.I),
    re.compile(r"scanned\s+by", re.I),
    re.compile(r"www-kanoon-ir", re.I),
)
_URL_ONLY_RE = re.compile(
    r"^(?:https?://|www\.)[\w.\-]+(?:\.[a-z]{2,})(?:/\S*)?$", re.I)


def is_brand_text(text: str) -> bool:
    """True for scanner-app branding / watermark-only lines."""
    if not text:
        return False
    s = text.strip()
    if any(p.search(s) for p in _BRAND_RES):
        return True
    if _URL_ONLY_RE.match(s):
        return True
    return False


def is_garbage_ocr_line(text: str, page_lang: str = "fa") -> bool:
    """True for OCR noise lines that are not real content.

    Drops scanner watermarks, URL-only lines, symbol-only noise
    («@ @ @»), dot/dash leaders, and short Latin-only fragments on a
    Persian page («cpl», «A bs =»). Real math (digits with an operator)
    is kept.
    """
    if not text:
        return True
    s = text.strip()
    if not s:
        return True
    if is_brand_text(s):
        return True
    has_ar = bool(ARABIC_LETTER.search(s))
    has_lat = bool(re.search(r"[A-Za-z]", s))
    has_digit = bool(re.search(r"[0-9۰-۹]", s))
    if not has_ar and not has_lat:
        # pure digits/symbols: keep only real math (2+ digits + operator)
        if has_digit and re.search(r"[=+\-×÷]", s) and \
                len(re.findall(r"[0-9۰-۹]", s)) >= 2:
            return False
        return True
    if re.fullmatch(r"[.\-_=+*~…\s]+", s):
        return True
    if page_lang == "fa" and not has_ar and has_lat:
        # Latin-only fragment on a Persian page: keep only real words
        words = re.findall(r"[A-Za-z]+", s)
        letters = sum(len(w) for w in words)
        if len(words) <= 2 and letters <= 3:
            return True
        if any(c in s for c in "@#$%^&*_=<>"):
            return True
    return False


def ocr_plausible_fraction(text: str) -> float:
    """Fraction of tokens that look like real words (≥2 Arabic letters
    or ≥3 Latin letters). Near 1.0 for a real text page; ~0.2 for a
    map/diagram page whose 'text' is tesseract reading graphics as
    letters. Used to tell a diagram page (drop the OCR noise, the
    images are the content) from a scanned text page (keep the OCR)."""
    tokens = text.split()
    if not tokens:
        return 0.0
    plausible = sum(1 for t in tokens
                    if len(ARABIC_LETTER.findall(t)) >= 2
                    or len(re.findall(r"[A-Za-z]", t)) >= 3)
    return plausible / len(tokens)


def is_low_quality_ocr_line(text: str, mean_conf: float) -> bool:
    """True for an OCR line that is almost certainly a misread — map
    and diagram labels, graphics read as text.

    A line is dropped when its letter tokens are mostly implausible
    (two-letter fragments like 'ee', 'سس' rather than real words), or
    when tesseract itself was unsure (mean word confidence below 50)
    AND the line is not clearly readable. Digits-only lines are never
    dropped here — they can be real math or table data — and a clearly
    plausible line (most tokens real words) is kept whatever its
    confidence, so a poorly scanned real page is never emptied.
    """
    tokens = text.split()
    letter_tokens = [t for t in tokens
                     if ARABIC_LETTER.search(t) or re.search(r"[A-Za-z]", t)]
    if not letter_tokens:
        return False
    plausible = sum(1 for t in letter_tokens
                    if len(ARABIC_LETTER.findall(t)) >= 2
                    or len(re.findall(r"[A-Za-z]", t)) >= 3)
    frac = plausible / len(letter_tokens)
    if len(letter_tokens) >= 3 and frac < 0.4:
        return True
    if mean_conf < 50 and frac < 0.7:
        return True
    return False


def is_logo_like_image(pixel_w: int, pixel_h: int, render_w_pt: float,
                       render_h_pt: float, file_bytes: int) -> bool:
    """True for a small graphic rendered far larger than its pixels —
    the signature of a scanner-app logo (e.g. the CamScanner 'CS' mark)
    blown up to a big on-page image. Real photos and 1:1 decorations
    are untouched.
    """
    if not pixel_w or not pixel_h or not render_w_pt:
        return False
    if max(pixel_w, pixel_h) >= 400 or file_bytes >= 50_000:
        return False
    upscale = max(render_w_pt / max(1, pixel_w),
                  render_h_pt / max(1, pixel_h))
    return upscale > 2.5

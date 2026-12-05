"""ZWNJ (نیم‌فاصله) preservation tests.

The book PDF stores ZWNJ as a hair space (U+200A) between letters, and
InDesign emits the char stream run-scrambled, so the extractor must
place joiners by geometry (see app/extract/pdf.py) and repair space-split
affixes only where unambiguous.
"""

from __future__ import annotations

import fitz

from app.extract import extract_file
from app.extract.common import normalize_persian_text, repair_persian_zwnj
from app.extract.pdf import _lines_of_page
from tests.make_samples import (SAMPLES, ZWNJ_PARA, ZWNJ_SPLIT_PARA,
                                ZWNJ_WORDS)

BOOK = "/home/hatch/workspace/user/files/G04_Ejtemai4_____________________.pdf_0_wtxe.pdf"


def all_text(result: dict) -> str:
    parts = []
    for page in result["pages"]:
        for b in page["blocks"]:
            if "text" in b:
                parts.append(b["text"])
    return "\n".join(parts)


def test_zwnj_words_preserved(tmp_path):
    """Synthetic Persian PDF: every ZWNJ word survives extraction."""
    result = extract_file(SAMPLES / "sample_zwnj.pdf", tmp_path)
    text = all_text(result)
    for word in ZWNJ_WORDS:
        assert word in text, f"ZWNJ word lost: {word!r} (got {text!r})"
    assert ZWNJ_PARA in " ".join(text.split())


def test_zwnj_no_misplaced_forms(tmp_path):
    """Joiners must not land inside a word («مغازه‌ی» -> «مغاز‌ه»)."""
    result = extract_file(SAMPLES / "sample_zwnj.pdf", tmp_path)
    text = all_text(result)
    for bad in ("مغاز‌ه", "محلّ‌هی", "شم‌ا", "پد‌ر", "کتاب‌ ها",
                "می‌ شود", "مغازه هایی"):
        assert bad not in text, f"misplaced ZWNJ form present: {bad!r}"


def test_zwnj_repair_space_split():
    """The repair pass joins space-split affixes only where confident."""
    fixed = repair_persian_zwnj(ZWNJ_SPLIT_PARA)
    assert "می‌شود" in fixed
    assert "کتاب‌ها" in fixed
    assert "می‌کنند" in fixed
    # 'کار ها' -> 'کار‌ها' (the ها suffix joins)
    assert "کار‌ها" in fixed
    # ambiguous words are left alone
    assert repair_persian_zwnj("تر شدن") == "تر شدن"


def test_hair_space_becomes_zwnj():
    """A hair space between two Arabic letters is a ZWNJ, not a space."""
    assert normalize_persian_text("می\u200aکنید") == "می\u200cکنید"
    assert normalize_persian_text("کتاب\u200aها") == "کتاب\u200cها"


def test_book_page20_sentence():
    """Real book, page 20: the exact sentence with correct ZWNJs."""
    doc = fitz.open(BOOK)
    page = doc[19]  # 0-based: page 20
    lines, _, _ = _lines_of_page(page, [])
    doc.close()
    text = " ".join(ln["text"] for ln in lines)
    expected = ("در محلّه‌ی شما چه مغازه‌هایی وجود دارند؟ "
                "مغازه‌هایی که نیازهای شما و خانواده‌تان را برطرف می‌کنند.")
    assert expected in " ".join(text.split()), f"got: {text!r}"

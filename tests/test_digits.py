"""Language-dependent digit tests: Persian/Arabic blocks use Persian
digits (۰۱۲۳۴۵۶۷۸۹), Latin blocks use Latin digits (0123456789)."""

from __future__ import annotations

from app.extract import extract_file
from app.extract.common import normalize_digits
from tests.make_samples import (DIGITS_AR_EXPECTED, DIGITS_EN_EXPECTED,
                                DIGITS_FA_EXPECTED, SAMPLES)


def all_text(result: dict) -> str:
    parts = []
    for page in result["pages"]:
        for b in page["blocks"]:
            if "text" in b:
                parts.append(b["text"])
    return "\n".join(parts)


def test_digits_persian_block(tmp_path):
    result = extract_file(SAMPLES / "sample_digits.pdf", tmp_path)
    assert DIGITS_FA_EXPECTED in all_text(result)


def test_digits_arabic_block(tmp_path):
    result = extract_file(SAMPLES / "sample_digits.pdf", tmp_path)
    assert DIGITS_AR_EXPECTED in all_text(result)


def test_digits_english_block(tmp_path):
    result = extract_file(SAMPLES / "sample_digits.pdf", tmp_path)
    assert DIGITS_EN_EXPECTED in all_text(result)


def test_digits_no_latin_in_persian(tmp_path):
    """No Latin digit survives inside the Persian paragraph."""
    result = extract_file(SAMPLES / "sample_digits.pdf", tmp_path)
    text = all_text(result)
    fa_line = [ln for ln in text.splitlines() if "کتاب در سال" in ln]
    assert fa_line
    assert not any(ch.isascii() and ch.isdigit() for ch in fa_line[0])


def test_normalize_digits_unit():
    assert normalize_digits("سال 1402 و ۳ کتاب", "fa") == "سال ۱۴۰۲ و ۳ کتاب"
    assert normalize_digits("year ۲۰۲۴ and ۳ books", "en") == "year 2024 and 3 books"
    # URLs / identifiers keep Latin digits whatever the block language
    assert normalize_digits("see https://x.ir/a2024", "fa") == "see https://x.ir/a2024"
    assert normalize_digits("file report2024.pdf", "fa") == "file report2024.pdf"

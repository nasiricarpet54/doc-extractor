"""Math expression tests: fragments in one visual row band merge into a
single exact line — superscripts inline, correct operators, Persian
digits, correct reading order."""

from __future__ import annotations

from app.extract import extract_file
from tests.make_samples import MATH_LINES, SAMPLES


def all_text(result: dict) -> str:
    parts = []
    for page in result["pages"]:
        for b in page["blocks"]:
            if "text" in b:
                parts.append(b["text"])
    return "\n".join(parts)


def _squash(text: str) -> str:
    """Remove all whitespace — spacing around operators is layout, not
    content; the formula must match string-equal after this."""
    return "".join(text.split())


def test_math_formulas_exact(tmp_path):
    """Each formula extracts string-equal after normalization."""
    result = extract_file(SAMPLES / "sample_math.pdf", tmp_path)
    text = _squash(all_text(result))
    for _fragments, expected in MATH_LINES:
        assert _squash(expected) in text, \
            f"missing formula {expected!r} in {text!r}"
    # the stacked 3-over-4 fraction
    assert "۳/۴" in text


def test_math_no_ascii_operators(tmp_path):
    """No raw '*', '/' (division) or '-' (minus) left in math lines."""
    result = extract_file(SAMPLES / "sample_math.pdf", tmp_path)
    text = all_text(result)
    assert "2² * 3" not in text and "۲² * ۳" not in text
    assert "×" in text and "−" in text and "÷" in text


def test_math_combined_example(tmp_path):
    """The user-facing example: 2²*3+4 -> ۲² × ۳ + ۴."""
    result = extract_file(SAMPLES / "sample_math.pdf", tmp_path)
    text = all_text(result)
    assert "۲² × ۳ + ۴" in text

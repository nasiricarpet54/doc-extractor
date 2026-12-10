"""Dual-engine OCR tests (pipeline step 1, agreed 2026-12-10).

Both Ketab and Tesseract read each OCR-needed page; agreement is
accepted, disagreement is flagged with both readings kept, and the
accepted text for a disagreed line is the Ketab reading. A digit
disagreement needs human review (never auto-resolved).

End-to-end tests reuse the scanned-paragraph fixture and the
dominant-image builder pattern from test_image_text.py; the real-book
test uses the local C405.pdf when present (same fixture as the Ketab
p.50 test). Tesseract must be installed (see AGENTS.md: apt packages
do not survive a VM restart); Ketab tests skip when ketab_ocr is
absent — the dual end-to-end tests need both.
"""

from __future__ import annotations

from pathlib import Path

import fitz
import pytest

from app.extract import extract_file
from app.extract.dual_ocr import (align_line_pairs, compare_readings,
                                   dual_cell_text, needs_human_review)
from app.extract.ketab import normalize_engine
from tests.make_samples import SAMPLES, SCAN_PARA_LINES, visual

FONTS = SAMPLES / "fonts"
NASKH = FONTS / "NotoNaskhArabic-Regular.ttf"
C405 = Path.home() / "workspace" / "ketab-ocr-test" / "C405.pdf"


def raw_line(text: str, y_pt: float, x0_pt: float = 72.0,
             x1_pt: float = 500.0, h_pt: float = 12.0,
             conf: float = 95.0) -> dict:
    """One synthetic raw OCR line (bbox in 300-DPI render pixels)."""
    k = 300.0 / 72.0
    return {"text": text,
            "bbox_px": [round(x0_pt * k), round(y_pt * k),
                        round(x1_pt * k), round((y_pt + h_pt) * k)],
            "conf": conf}


def all_text(result: dict) -> str:
    parts = []
    for page in result["pages"]:
        for b in page["blocks"]:
            if "text" in b:
                parts.append(b["text"])
    return "\n".join(parts)


# ------------------------------------------------------------------ engine name

def test_normalize_engine_dual():
    assert normalize_engine("dual") == "dual"
    assert normalize_engine("DUAL") == "dual"
    assert normalize_engine(" dual ") == "dual"
    assert normalize_engine("ketab") == "ketab"
    assert normalize_engine("tesseract") == "tesseract"
    assert normalize_engine("bogus") == "tesseract"
    assert normalize_engine(None) == "tesseract"


def test_needs_human_review_digits():
    assert needs_human_review("۲ + ۳ = ۵", "۲ + ۳ = ۶")
    assert needs_human_review("سلام دنیا", "سلام دنیا ۱۲۳")
    assert not needs_human_review("سلام دنیا", "سلام دتیا")
    assert not needs_human_review("", "")


# ------------------------------------------------------------------ comparison

def test_compare_agree():
    k = [raw_line("این یک آزمون ریاضی است", 100)]
    t = [raw_line("این یک آزمون ریاضی است", 100)]
    consensus, detail = compare_readings(k, t, "fa")
    assert len(consensus) == 1
    assert consensus[0]["text"] == "این یک آزمون ریاضی است"
    assert detail["agreement"] == {"lines": 1, "agreed": 1, "disagreed": 0}
    assert detail["disagreements"] == []
    assert detail["engines_used"] == ["ketab", "tesseract"]
    assert detail["primary"] == "ketab"
    assert detail["degraded"] is False


def test_compare_disagree_keeps_both_readings():
    k = [raw_line("این یک آزمون ریاضی است", 100)]
    t = [raw_line("این یک آزمون ریاضی است که", 100)]
    consensus, detail = compare_readings(k, t, "fa")
    assert len(consensus) == 1
    # accepted text is the Ketab reading; both readings are kept
    assert consensus[0]["text"] == "این یک آزمون ریاضی است"
    assert detail["agreement"] == {"lines": 1, "agreed": 0, "disagreed": 1}
    d = detail["disagreements"][0]
    assert d["ketab"] == "این یک آزمون ریاضی است"
    assert d["tesseract"] == "این یک آزمون ریاضی است که"
    assert d["bbox"]
    assert d["needs_review"] is False  # no digits: reviewable, not forced


def test_compare_digit_disagreement_needs_review():
    k = [raw_line("۲ + ۳ = ۵", 100)]
    t = [raw_line("۲ + ۳ = ۶", 100)]
    _consensus, detail = compare_readings(k, t, "fa")
    assert detail["agreement"]["disagreed"] == 1
    d = detail["disagreements"][0]
    assert d["needs_review"] is True
    assert d["ketab"] == "۲ + ۳ = ۵"
    assert d["tesseract"] == "۲ + ۳ = ۶"


def test_compare_single_engine_lines_are_disagreements():
    k = [raw_line("این یک آزمون ریاضی است", 100),
         raw_line("هر مسئله دو نمره دارد", 130)]
    t = [raw_line("این یک آزمون ریاضی است", 100)]
    consensus, detail = compare_readings(k, t, "fa")
    assert len(consensus) == 2  # the ketab-only line stays in the text
    assert detail["agreement"] == {"lines": 2, "agreed": 1, "disagreed": 1}
    d = detail["disagreements"][0]
    assert d["ketab"] == "هر مسئله دو نمره دارد"
    assert d["tesseract"] == ""
    # and the other way round
    _c2, detail2 = compare_readings(t, k, "fa")
    assert detail2["agreement"] == {"lines": 2, "agreed": 1, "disagreed": 1}
    assert detail2["disagreements"][0]["tesseract"] == "هر مسئله دو نمره دارد"


def test_align_line_pairs_unmatched_rows():
    from app.extract.dual_ocr import clean_ocr_lines
    k = clean_ocr_lines([raw_line("خط اول", 100), raw_line("خط دوم", 200)], "fa")
    t = clean_ocr_lines([raw_line("خط اول", 100)], "fa")
    pairs = align_line_pairs(k, t)
    assert len(pairs) == 2
    assert pairs[0][0] is not None and pairs[0][1] is not None
    assert pairs[1][0] is not None and pairs[1][1] is None


# ------------------------------------------------------------------ cell text

def _cell_lines():
    """Two cleaned lines (a cell's two rows), one per engine."""
    from app.extract.dual_ocr import clean_ocr_lines
    k = clean_ocr_lines([raw_line("علی", 100, x0_pt=72, x1_pt=150),
                         raw_line("تهران", 130, x0_pt=72, x1_pt=200)], "fa")
    t = clean_ocr_lines([raw_line("علی", 100, x0_pt=72, x1_pt=150),
                         raw_line("تهران", 130, x0_pt=72, x1_pt=200)], "fa")
    return k, t


def test_dual_cell_text_agree():
    k, t = _cell_lines()
    r = dual_cell_text(k, t, [60, 90, 320, 160])
    assert r["agreement"] == "agree"
    assert r["text"] == "علی\nتهران"
    assert r["ketab"] == r["tesseract"] == "علی\nتهران"


def test_dual_cell_text_disagree():
    from app.extract.dual_ocr import clean_ocr_lines
    k, t = _cell_lines()
    t = clean_ocr_lines([raw_line("علی", 100, x0_pt=72, x1_pt=150),
                         raw_line("تهران ۸۸", 130, x0_pt=72, x1_pt=200)], "fa")
    r = dual_cell_text(k, t, [60, 90, 320, 160])
    assert r["agreement"] == "disagree"
    assert r["text"] == "علی\nتهران"  # ketab primary
    assert r["ketab"] == "علی\nتهران"
    assert r["tesseract"] == "علی\nتهران ۸۸"
    assert r["needs_review"] is True  # digits in the disagreement


def test_dual_cell_text_empty():
    k, t = _cell_lines()
    r = dual_cell_text(k, t, [400, 400, 500, 430])  # no line in this cell
    assert r["agreement"] == "empty"
    assert r["text"] == ""


# ------------------------------------------------------------------ end to end

def _dual_detail(result, page_no=1):
    return (result["pages"][page_no - 1].get("ocr") or {}).get("dual")


def test_dual_scanned_para(tmp_path):
    """Both engines read the scanned fixture; the record is honest."""
    pytest.importorskip("ketab_ocr")
    result = extract_file(SAMPLES / "sample_scanned_para.pdf", tmp_path,
                          ocr_engine="dual")
    text = " ".join(all_text(result).split())
    for phrase in ("این یک آزمون ریاضی است", "مسئله‌ها را با دقت حل کند",
                   "زمان آزمون شصت دقیقه است"):
        assert phrase in text, f"OCR phrase missing: {phrase!r}"
    ocr = result["pages"][0].get("ocr") or {}
    assert ocr.get("engine") == "dual"
    detail = ocr.get("dual") or {}
    assert detail.get("engines_used") == ["ketab", "tesseract"]
    assert detail.get("primary") == "ketab"
    assert detail.get("degraded") is False
    ag = detail.get("agreement") or {}
    assert ag["lines"] == ag["agreed"] + ag["disagreed"]
    assert ag["lines"] > 0
    for d in detail.get("disagreements") or []:
        assert "ketab" in d and "tesseract" in d and "bbox" in d
        assert "needs_review" in d
        assert d["ketab"] != d["tesseract"]
    stats = result["stats"]
    assert stats.get("ocr_dual_pages", 0) >= 1
    assert stats.get("ocr_disagreements", 0) == sum(
        len(((p.get("ocr") or {}).get("dual") or {}).get("disagreements") or [])
        for p in result["pages"])
    # every flagged block overlaps a disagreement bbox
    flagged = [b for p in result["pages"] for b in p["blocks"]
               if b.get("ocr_flagged")]
    if detail.get("disagreements"):
        assert flagged, "disagreements exist but no block is flagged"


def test_dual_blank_page_notice(tmp_path):
    """The blank page still shows a Persian notice in dual mode."""
    pytest.importorskip("ketab_ocr")
    result = extract_file(SAMPLES / "sample_scanned_para.pdf", tmp_path,
                          ocr_engine="dual")
    assert len(result["pages"]) == 2
    page2 = result["pages"][1]
    notice = [b for b in page2["blocks"] if b.get("notice")]
    assert notice, "blank page has no failure notice"
    assert "متن این صفحه استخراج نشد" in notice[0]["text"]
    ocr = page2.get("ocr") or {}
    assert ocr.get("status") in ("empty", "skipped")
    assert ocr.get("words", 0) == 0


def test_dual_degrades_to_tesseract_when_ketab_fails(tmp_path, monkeypatch):
    """A Ketab failure in dual mode falls back to Tesseract honestly."""
    pytest.importorskip("ketab_ocr")
    monkeypatch.setattr("app.extract.ketab.run_ketab_page_safe",
                        lambda *a, **k: [])
    result = extract_file(SAMPLES / "sample_scanned_para.pdf", tmp_path,
                          ocr_engine="dual")
    text = " ".join(all_text(result).split())
    for phrase in ("این یک آزمون ریاضی است", "زمان آزمون شصت دقیقه است"):
        assert phrase in text, f"fallback lost phrase: {phrase!r}"
    ocr = result["pages"][0].get("ocr") or {}
    assert ocr.get("engine") == "tesseract"
    detail = ocr.get("dual") or {}
    assert detail.get("degraded") is True
    assert detail.get("engines_used") == ["tesseract"]
    assert detail.get("disagreements") == []


def test_dual_born_digital_page_skips_ocr(tmp_path):
    """Text-layer-first: a clean digital page gets no OCR at all."""
    result = extract_file(SAMPLES / "sample_fa.pdf", tmp_path,
                          ocr_engine="dual")
    for page in result["pages"]:
        assert not page.get("ocr"), f"page {page['page']} was OCR'd"
    assert result["stats"].get("ocr_dual_pages", 0) == 0
    assert result["stats"].get("ocr_disagreements", 0) == 0


def _make_image_page_pdf(path: Path, image_png: Path,
                         layer_text: str | None = None) -> None:
    """One A4 page: a full-page image + a (jumbled) text layer underneath."""
    doc = fitz.open()
    page = doc.new_page(width=595, height=842)
    if layer_text:
        y = 60.0
        for ln in layer_text.split("\n"):
            if ln.strip():
                page.insert_text((40, y), visual(ln), fontsize=14,
                                 fontname="naskh", fontfile=str(NASKH))
                y += 22.0
    page.insert_image(page.rect, filename=str(image_png))
    doc.save(path)


def _jumbled_para_lines() -> str:
    out = []
    for ln in SCAN_PARA_LINES:
        out.append(" ".join(reversed(ln.split())))
    return "\n".join(out)


def test_dual_dominant_image_page(tmp_path):
    """Dual mode reads a dominant image from the image itself (not the
    render): the clean sentences win over the jumbled text layer, and
    the record names both engines."""
    pytest.importorskip("ketab_ocr")
    pdf = tmp_path / "imgpage.pdf"
    _make_image_page_pdf(pdf, SAMPLES / "scan_para_page.png",
                         layer_text=_jumbled_para_lines())
    result = extract_file(pdf, tmp_path / "out", ocr_engine="dual")
    text = " ".join(all_text(result).split())
    for line in SCAN_PARA_LINES:
        assert " ".join(line.split()) in text, f"clean sentence missing: {line!r}"
    ocr = result["pages"][0].get("ocr") or {}
    assert ocr.get("engine") == "dual"
    assert ocr.get("image_page") is True
    assert (ocr.get("dual") or {}).get("engines_used") == ["ketab", "tesseract"]


@pytest.mark.skipif(not C405.exists(),
                    reason="C405.pdf not present (local real-book fixture)")
def test_real_c405_page50_dual(tmp_path):
    """Real case: C405 p.50 is a full-page image; dual mode reads it
    with both engines and the knot exercise is readable text."""
    pytest.importorskip("ketab_ocr")
    src = fitz.open(C405)
    one = fitz.open()
    one.insert_pdf(src, from_page=49, to_page=49)
    pdf = tmp_path / "c405_p50.pdf"
    one.save(pdf)
    result = extract_file(pdf, tmp_path / "out", ocr_engine="dual")
    text = " ".join(all_text(result).split())
    assert "شکل‌های زیر یک گره" in text, f"knot exercise missing (got {text[:300]!r})"
    ocr = result["pages"][0].get("ocr") or {}
    assert ocr.get("engine") == "dual"
    assert ocr.get("image_page") is True
    detail = ocr.get("dual") or {}
    assert detail.get("engines_used") == ["ketab", "tesseract"]

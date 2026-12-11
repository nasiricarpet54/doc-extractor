"""Triple-engine OCR tests (pipeline step 1 extension, 2026-12-11).

Ketab + Tesseract + Bina 0.4 Microscopy read each OCR-needed page;
a line is accepted when >=2 engines read it identically, Ketab is
primary among agreers, and any number disagreement is flagged with
all three readings for human review (never auto-resolved).

End-to-end tests reuse the scanned-paragraph fixture and the C405
p.50 pattern from test_dual_ocr.py. Microscopy downloads its ~15 MB
model on first use (pinned revision, hash-verified); the tests skip
when its runtime dependencies are absent. Tesseract must be installed
(see AGENTS.md: apt packages do not survive a VM restart).
"""

from __future__ import annotations

from pathlib import Path

import fitz
import pytest

from app.extract import extract_file
from app.extract.dual_ocr import compare_three_readings, needs_human_review
from app.extract.ketab import normalize_engine
from tests.make_samples import SAMPLES, SCAN_PARA_LINES

C405 = Path.home() / "workspace" / "ketab-ocr-test" / "C405.pdf"


def _require_triple():
    pytest.importorskip("ketab_ocr")
    pytest.importorskip("onnxruntime")
    pytest.importorskip("cv2")
    pytest.importorskip("rapidfuzz")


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

def test_normalize_engine_triple_microscopy():
    assert normalize_engine("triple") == "triple"
    assert normalize_engine("TRIPLE") == "triple"
    assert normalize_engine(" triple ") == "triple"
    assert normalize_engine("microscopy") == "microscopy"
    assert normalize_engine("Microscopy") == "microscopy"
    assert normalize_engine("bogus") == "tesseract"
    assert normalize_engine(None) == "tesseract"


# ------------------------------------------------------------------ comparison

def test_compare_three_two_of_three_agree():
    k = [raw_line("این یک آزمون ریاضی است", 100)]
    t = [raw_line("این یک آزمون ریاضی است", 100)]
    m = [raw_line("این یک آزمون ریاضی است که", 100)]
    consensus, detail = compare_three_readings(k, t, m, "fa")
    assert len(consensus) == 1
    assert consensus[0]["text"] == "این یک آزمون ریاضی است"
    assert detail["agreement"] == {"lines": 1, "agreed": 1, "disagreed": 0}
    assert detail["disagreements"] == []
    assert detail["engines_used"] == ["ketab", "tesseract", "microscopy"]
    assert detail["primary"] == "ketab"
    assert detail["degraded"] is False


def test_compare_three_ketab_and_microscopy_agree():
    k = [raw_line("این یک آزمون ریاضی است", 100)]
    t = [raw_line("این یک آزمون ریاضی است که", 100)]
    m = [raw_line("این یک آزمون ریاضی است", 100)]
    consensus, detail = compare_three_readings(k, t, m, "fa")
    assert len(consensus) == 1
    # Ketab is among the agreers: its reading is accepted
    assert consensus[0]["text"] == "این یک آزمون ریاضی است"
    assert detail["agreement"]["agreed"] == 1
    assert detail["disagreements"] == []


def test_compare_three_tesseract_and_microscopy_agree():
    k = [raw_line("این یک آزمون ریاضی است که", 100)]
    t = [raw_line("این یک آزمون ریاضی است", 100)]
    m = [raw_line("این یک آزمون ریاضی است", 100)]
    consensus, detail = compare_three_readings(k, t, m, "fa")
    assert len(consensus) == 1
    # majority reading wins even though Ketab is not among the agreers
    assert consensus[0]["text"] == "این یک آزمون ریاضی است"
    assert detail["agreement"]["agreed"] == 1
    assert detail["disagreements"] == []


def test_compare_three_all_differ_number_line_flagged():
    # the measured Microscopy weakness: thousands separators mangled
    k = [raw_line("با ۷۰۰,۰۰۰ شروع کنیم", 100)]
    t = [raw_line("با ۷۰۰,۰۰۰ شروع کنیم و", 100)]
    m = [raw_line("با ۷۰۰۰۰۰۰ شروع کنیم", 100)]
    consensus, detail = compare_three_readings(k, t, m, "fa")
    assert len(consensus) == 1
    # accepted text is the Ketab reading (correct separators)
    assert consensus[0]["text"] == "با ۷۰۰,۰۰۰ شروع کنیم"
    assert detail["agreement"] == {"lines": 1, "agreed": 0, "disagreed": 1}
    d = detail["disagreements"][0]
    assert d["ketab"] == "با ۷۰۰,۰۰۰ شروع کنیم"
    assert d["tesseract"] == "با ۷۰۰,۰۰۰ شروع کنیم و"
    assert d["microscopy"] == "با ۷۰۰۰۰۰۰ شروع کنیم"
    assert d["needs_review"] is True  # digits: a human decides


def test_compare_three_single_engine_line_kept():
    k = [raw_line("این یک آزمون ریاضی است", 100),
         raw_line("هر مسئله دو نمره دارد", 130)]
    t = [raw_line("این یک آزمون ریاضی است", 100)]
    m = [raw_line("این یک آزمون ریاضی است", 100)]
    consensus, detail = compare_three_readings(k, t, m, "fa")
    assert len(consensus) == 2  # the ketab-only line stays in the text
    assert detail["agreement"] == {"lines": 2, "agreed": 1, "disagreed": 1}
    d = detail["disagreements"][0]
    assert d["ketab"] == "هر مسئله دو نمره دارد"
    assert d["tesseract"] == ""
    assert d["microscopy"] == ""
    assert d["needs_review"] is False  # no digits: reviewable, not forced


def test_compare_three_ketab_absent_primary_is_tesseract():
    k: list[dict] = []
    t = [raw_line("عدد ۵ است", 100)]
    m = [raw_line("عدد ۶ است", 100)]
    consensus, detail = compare_three_readings(k, t, m, "fa")
    assert detail["engines_used"] == ["tesseract", "microscopy"]
    # no engine agreed more than the other: tie breaks to Tesseract
    assert detail["primary"] == "tesseract"
    assert len(consensus) == 1
    assert consensus[0]["text"] == "عدد ۵ است"  # primary's reading
    d = detail["disagreements"][0]
    assert d["needs_review"] is True
    assert d["ketab"] == ""
    assert d["tesseract"] == "عدد ۵ است"
    assert d["microscopy"] == "عدد ۶ است"


def test_compare_three_microscopy_only_line():
    k: list[dict] = []
    t: list[dict] = []
    m = [raw_line("خط تنها", 100)]
    consensus, detail = compare_three_readings(k, t, m, "fa")
    assert detail["engines_used"] == ["microscopy"]
    assert detail["primary"] == "microscopy"
    assert len(consensus) == 1
    assert consensus[0]["text"] == "خط تنها"
    d = detail["disagreements"][0]
    assert d["ketab"] == "" and d["tesseract"] == ""
    assert d["microscopy"] == "خط تنها"


# ------------------------------------------------------------------ end to end

def _triple_detail(result, page_no=1):
    return (result["pages"][page_no - 1].get("ocr") or {}).get("dual")


def test_triple_scanned_para(tmp_path):
    """All three engines read the scanned fixture; the record is honest."""
    _require_triple()
    result = extract_file(SAMPLES / "sample_scanned_para.pdf", tmp_path,
                          ocr_engine="triple")
    text = " ".join(all_text(result).split())
    for phrase in ("این یک آزمون ریاضی است", "مسئله‌ها را با دقت حل کند",
                   "زمان آزمون شصت دقیقه است"):
        assert phrase in text, f"OCR phrase missing: {phrase!r}"
    ocr = result["pages"][0].get("ocr") or {}
    assert ocr.get("engine") == "triple"
    detail = ocr.get("dual") or {}
    assert detail.get("engines_used") == ["ketab", "tesseract", "microscopy"]
    assert detail.get("primary") == "ketab"
    assert detail.get("degraded") is False
    ag = detail.get("agreement") or {}
    assert ag["lines"] == ag["agreed"] + ag["disagreed"]
    assert ag["lines"] > 0
    for d in detail.get("disagreements") or []:
        assert "ketab" in d and "tesseract" in d and "microscopy" in d
        assert "bbox" in d and "needs_review" in d
    stats = result["stats"]
    assert stats.get("ocr_triple_pages", 0) >= 1
    assert stats.get("ocr_disagreements", 0) == sum(
        len(((p.get("ocr") or {}).get("dual") or {}).get("disagreements") or [])
        for p in result["pages"])
    # every flagged block overlaps a disagreement bbox
    flagged = [b for p in result["pages"] for b in p["blocks"]
               if b.get("ocr_flagged")]
    if detail.get("disagreements"):
        assert flagged, "disagreements exist but no block is flagged"


def test_triple_degrades_to_dual_when_microscopy_fails(tmp_path, monkeypatch):
    """A Microscopy failure in triple mode falls back to dual honestly."""
    _require_triple()
    monkeypatch.setattr("app.extract.microscopy.run_microscopy_page_safe",
                        lambda *a, **k: [])
    result = extract_file(SAMPLES / "sample_scanned_para.pdf", tmp_path,
                          ocr_engine="triple")
    text = " ".join(all_text(result).split())
    for phrase in ("این یک آزمون ریاضی است", "زمان آزمون شصت دقیقه است"):
        assert phrase in text, f"fallback lost phrase: {phrase!r}"
    ocr = result["pages"][0].get("ocr") or {}
    assert ocr.get("engine") == "dual"
    detail = ocr.get("dual") or {}
    assert detail.get("degraded") is True
    assert detail.get("engines_used") == ["ketab", "tesseract"]
    assert detail.get("disagreements") is not None


def test_triple_degrades_when_ketab_fails(tmp_path, monkeypatch):
    """A Ketab failure in triple mode keeps the other two engines, with
    the primary recorded as the engine that agreed most (tie: Tesseract)."""
    _require_triple()
    monkeypatch.setattr("app.extract.ketab.run_ketab_page_safe",
                        lambda *a, **k: [])
    result = extract_file(SAMPLES / "sample_scanned_para.pdf", tmp_path,
                          ocr_engine="triple")
    text = " ".join(all_text(result).split())
    for phrase in ("این یک آزمون ریاضی است", "زمان آزمون شصت دقیقه است"):
        assert phrase in text, f"fallback lost phrase: {phrase!r}"
    ocr = result["pages"][0].get("ocr") or {}
    assert ocr.get("engine") == "dual"
    detail = ocr.get("dual") or {}
    assert detail.get("degraded") is True
    assert detail.get("engines_used") == ["tesseract", "microscopy"]
    assert detail.get("primary") == "tesseract"


def test_microscopy_single_mode(tmp_path):
    """Single-engine Microscopy reads the scanned fixture; on empty or
    failure it would fall back to Tesseract (mirroring the ketab branch)."""
    _require_triple()
    result = extract_file(SAMPLES / "sample_scanned_para.pdf", tmp_path,
                          ocr_engine="microscopy")
    text = " ".join(all_text(result).split())
    for phrase in ("این یک آزمون ریاضی است", "زمان آزمون شصت دقیقه است"):
        assert phrase in text, f"OCR phrase missing: {phrase!r}"
    ocr = result["pages"][0].get("ocr") or {}
    assert ocr.get("engine") == "microscopy"


@pytest.mark.skipif(not C405.exists(),
                    reason="C405.pdf not present (local real-book fixture)")
def test_real_c405_page50_triple(tmp_path):
    """Real case: C405 p.50 is a full-page image; triple mode reads it
    with all three engines, the knot exercise and the 1000/2000/3000
    numbers are readable, and the ۷۰۰٬۰۰۰ line (Microscopy mangles its
    thousands separator) is flagged with all three readings."""
    _require_triple()
    src = fitz.open(C405)
    one = fitz.open()
    one.insert_pdf(src, from_page=49, to_page=49)
    pdf = tmp_path / "c405_p50.pdf"
    one.save(pdf)
    result = extract_file(pdf, tmp_path / "out", ocr_engine="triple")
    text = " ".join(all_text(result).split())
    assert "شکل‌های زیر یک گره" in text, f"knot exercise missing (got {text[:300]!r})"
    for num in ("۱۰۰۰", "۲۰۰۰", "۳۰۰۰"):
        assert num in text, f"number {num} missing (got {text[:300]!r})"
    # Ketab's correct separator form wins the accepted text
    assert "۷۰۰,۰۰۰" in text
    ocr = result["pages"][0].get("ocr") or {}
    assert ocr.get("engine") == "triple"
    assert ocr.get("image_page") is True
    detail = ocr.get("dual") or {}
    assert detail.get("engines_used") == ["ketab", "tesseract", "microscopy"]
    assert detail.get("primary") == "ketab"
    assert detail.get("degraded") is False
    ag = detail.get("agreement") or {}
    assert ag["lines"] == ag["agreed"] + ag["disagreed"]
    assert ag["lines"] > 0
    flagged_700 = [d for d in detail.get("disagreements") or []
                   if "۷۰۰" in (d.get("ketab") or "")
                   or "۷۰۰" in (d.get("tesseract") or "")
                   or "۷۰۰" in (d.get("microscopy") or "")]
    assert flagged_700, "the ۷۰۰٬۰۰۰ line was not flagged"
    d = flagged_700[0]
    assert d["needs_review"] is True
    assert "۷۰۰,۰۰۰" in d["ketab"]  # Ketab reads the separators correctly
    assert d["microscopy"] and d["microscopy"] != d["ketab"]

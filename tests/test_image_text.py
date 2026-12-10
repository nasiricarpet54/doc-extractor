"""Text-bearing images: a page that is (nearly) one big image must be
read as TEXT, not filed away as a picture.

The case (C405 p.50, a full-page "معما و سرگرمی" image, 84% of the
page): the born-digital text layer scrambles the knot exercise while
the image holds it cleanly — Ketab reads it perfectly, Tesseract
nearly so. Before this change the extractor trusted the jumbled layer
and the clean text was lost.

Rule (see app/extract/pdf.py): when ONE embedded image covers >= 70%
of the page, the page is OCR'd with the job's engine; the OCR text
replaces the text layer only when it is substantial (>= 10 words and
plausible fraction >= 0.5). A full-page photo keeps its text layer.

The synthetic page reuses the scanned-paragraph fixture PNG as the
full-page image (Ketab reads it at CER 0.00%) with a JUMBLED text
layer on top; the real-book test uses C405 p.50 when the local
C405.pdf is present.
"""

from __future__ import annotations

from pathlib import Path

import fitz
import pytest
from PIL import Image

from app.extract import extract_file
from app.extract.pdf import _dominant_image_cover
from tests.make_samples import SAMPLES, SCAN_PARA_LINES, visual

FONTS = SAMPLES / "fonts"
NASKH = FONTS / "NotoNaskhArabic-Regular.ttf"
C405 = Path.home() / "workspace" / "ketab-ocr-test" / "C405.pdf"


def all_text(result: dict) -> str:
    parts = []
    for page in result["pages"]:
        for b in page["blocks"]:
            if "text" in b:
                parts.append(b["text"])
    return "\n".join(parts)


def make_image_page_pdf(path: Path, image_png: Path, layer_text: str | None = None,
                        image_rect=None) -> None:
    """One A4 page: the image (full page by default) + a text layer.

    ``layer_text`` is inserted with the Naskh font so the text layer
    carries it (its visual rendering does not matter for the test).
    """
    doc = fitz.open()
    page = doc.new_page(width=595, height=842)
    # the text layer goes UNDER the image (like C405 p.50: the image sits
    # on top of a jumbled text layer) — the render shows only the image,
    # but the text layer still carries the words.
    if layer_text:
        y = 60.0
        for ln in layer_text.split("\n"):
            if ln.strip():
                # visual order, like a naive PDF writer (the extractor's
                # normalization turns it back into logical order)
                page.insert_text((40, y), visual(ln), fontsize=14,
                                 fontname="naskh", fontfile=str(NASKH))
                y += 22.0
    rect = image_rect if image_rect is not None else page.rect
    page.insert_image(rect, filename=str(image_png))
    doc.save(path)


def jumbled_para_lines() -> str:
    """The fixture sentences with their words reversed (a jumbled layer)."""
    out = []
    for ln in SCAN_PARA_LINES:
        out.append(" ".join(reversed(ln.split())))
    return "\n".join(out)


def test_dominant_image_cover(tmp_path):
    img = SAMPLES / "scan_para_page.png"
    full = tmp_path / "full.pdf"
    make_image_page_pdf(full, img)
    with fitz.open(full) as doc:
        assert _dominant_image_cover(doc[0]) >= 0.7
    small = tmp_path / "small.pdf"
    make_image_page_pdf(small, img, image_rect=fitz.Rect(40, 40, 140, 140))
    with fitz.open(small) as doc:
        assert _dominant_image_cover(doc[0]) < 0.7


def test_dominant_image_page_uses_ocr_text_ketab(tmp_path):
    """The image's clean sentences win over the jumbled text layer (Ketab)."""
    pytest.importorskip("ketab_ocr")
    pdf = tmp_path / "imgpage.pdf"
    make_image_page_pdf(pdf, SAMPLES / "scan_para_page.png",
                        layer_text=jumbled_para_lines())
    result = extract_file(pdf, tmp_path / "out", ocr_engine="ketab")
    text = " ".join(all_text(result).split())
    for line in SCAN_PARA_LINES:
        assert " ".join(line.split()) in text, f"clean sentence missing: {line!r}"
    assert text.index("آزمون ریاضی") < text.index("شصت دقیقه")
    ocr = result["pages"][0].get("ocr") or {}
    assert ocr.get("engine") == "ketab"
    assert ocr.get("image_page") is True


def test_dominant_image_page_uses_ocr_text_tesseract(tmp_path):
    """Same page with the default engine: key phrases from the image."""
    pdf = tmp_path / "imgpage.pdf"
    make_image_page_pdf(pdf, SAMPLES / "scan_para_page.png",
                        layer_text=jumbled_para_lines())
    result = extract_file(pdf, tmp_path / "out")
    text = " ".join(all_text(result).split())
    # Tesseract is sloppy on this fixture (known: «نمره»→«مره», stray
    # "sub"/"AS" tokens) — assert the phrases it does read, in order,
    # which proves the image text (not the jumbled layer) won.
    for phrase in ("این یک آزمون ریاضی است", "مسئله‌ها را با دقت حل",
                   "زمان آزمون شصت دقیقه است"):
        assert phrase in text, f"phrase missing: {phrase!r} (got {text!r})"
    assert text.index("آزمون ریاضی") < text.index("شصت دقیقه")
    ocr = result["pages"][0].get("ocr") or {}
    assert ocr.get("engine") == "tesseract"
    assert ocr.get("image_page") is True


def test_dominant_photo_keeps_text_layer(tmp_path):
    """A full-page photo with a caption: the caption (text layer) wins."""
    photo = tmp_path / "photo.png"
    im = Image.new("RGB", (1200, 1600))
    px = im.load()
    for y in range(1600):
        for x in range(1200):
            px[x, y] = (x % 256, y % 256, 128)
    im.save(photo)
    pdf = tmp_path / "photo.pdf"
    make_image_page_pdf(pdf, photo, layer_text="این یک زیرنویس واقعی است")
    result = extract_file(pdf, tmp_path / "out")
    text = " ".join(all_text(result).split())
    assert "این یک زیرنویس واقعی است" in text
    # no OCR record: the page was read from its text layer, not OCR'd
    assert not result["pages"][0].get("ocr")


@pytest.mark.skipif(not C405.exists(), reason="C405.pdf not present (local real-book fixture)")
def test_real_c405_page50_ketab(tmp_path):
    """Real case: C405 p.50 is a full-page image; its text is in the image."""
    pytest.importorskip("ketab_ocr")
    src = fitz.open(C405)
    one = fitz.open()
    one.insert_pdf(src, from_page=49, to_page=49)
    pdf = tmp_path / "c405_p50.pdf"
    one.save(pdf)
    result = extract_file(pdf, tmp_path / "out", ocr_engine="ketab")
    text = " ".join(all_text(result).split())
    assert "شکل‌های زیر یک گره" in text, f"knot exercise missing (got {text[:300]!r})"
    assert "خانم احمدی" in text
    assert result["pages"][0].get("ocr", {}).get("image_page") is True

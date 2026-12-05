"""Precision quality pass: double-struck text, vector charts, image
labels and the DOCX font.

Root causes (verified against the real book, مطالعات اجتماعی چهارم
دبستان, 120 pages):
- InDesign draws some text twice — the same heading in two spans at
  the same place, a page number in two lines a few pt apart, or two
  spans offset by a glyph width. Without dedupe the heading rebuilds
  with every letter doubled («سفری به تخت جمشید» -> «سسففرریی ببهه
  تتخختت ججمششیید») and a page number «۲۹» becomes «۲۹۲۹».
- pdfplumber mistakes a bar chart's gridlines for a table; the phantom
  table's bbox then vetoes the vector-chart render, so the chart never
  renders and only its axis labels remain as scattered text.
- Map/chart labels (place names, tick values) sit inside an image's
  bbox and render as full-width paragraphs with huge gaps; they must
  be drawn over the image as overlays instead.
- DOCX runs were set in Vazirmatn (not installed on Windows) so Word
  fell back to Times New Roman; Persian runs must use Tahoma.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from docx import Document
from reportlab.lib.pagesizes import A4
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen import canvas

from app.extract import extract_file
from app.render_book import render_book_html
from app.render_docx import FONT as DOCX_FONT
from app.render_docx import write_document_docx
from tests.make_samples import SAMPLES, get_font, visual

HEADING = "سفری به تخت جمشید"


def _pdf_with_double_heading(tmp_path: Path, offset: tuple[float, float]) -> Path:
    """One page with the same Persian heading drawn twice: once at the
    base position, once shifted by ``offset`` (reportlab points, +x
    right, +y up). offset (0, 0) is the exact double-strike; (4, 2)
    mirrors the real book's offset copies."""
    font = get_font()
    pdfmetrics.registerFont(TTFont("Vazir", str(font)))
    W, H = A4
    out = tmp_path / "double.pdf"
    c = canvas.Canvas(str(out), pagesize=A4)
    c.setFont("Vazir", 20)
    c.drawRightString(W - 50, H - 100, visual(HEADING))
    c.drawRightString(W - 50 + offset[0], H - 100 + offset[1],
                      visual(HEADING))
    # body text so the page takes the text branch (not the OCR branch,
    # which needs >= 20 plain chars to even try)
    c.setFont("Vazir", 12)
    c.drawRightString(W - 50, H - 160,
                      visual("این بند متن بدنه است تا صفحه متن‌دار باشد."))
    c.showPage()
    c.save()
    return out


def _page_text(result: dict, page_no: int) -> str:
    parts = []
    for b in result["pages"][page_no - 1]["blocks"]:
        if "text" in b:
            parts.append(b["text"])
        if b.get("type") == "table":
            for row in b["rows"]:
                parts.extend(row)
    return "\n".join(parts)


def test_double_struck_heading_exact(tmp_path):
    """The same heading drawn twice at the same place reads once."""
    result = extract_file(_pdf_with_double_heading(tmp_path, (0, 0)), tmp_path)
    text = _page_text(result, 1)
    assert HEADING in text, text
    assert "سسففرریی" not in text
    assert text.count(HEADING) == 1, text


def test_double_struck_heading_offset(tmp_path):
    """The same heading drawn twice, the copy shifted ~4pt right and
    ~2pt up (the real book's offset double-draw), reads once."""
    result = extract_file(_pdf_with_double_heading(tmp_path, (4, 2)), tmp_path)
    text = _page_text(result, 1)
    assert HEADING in text, text
    assert "سسففرریی" not in text
    assert text.count(HEADING) == 1, text


def test_double_struck_page_number(tmp_path):
    """A page number drawn twice, offset like the book's footer
    («۵۳» in two lines ~4pt apart), reads once, not «۵۳۵۳»."""
    font = get_font()
    pdfmetrics.registerFont(TTFont("Vazir", str(font)))
    W, H = A4
    out = tmp_path / "pagenum.pdf"
    c = canvas.Canvas(str(out), pagesize=A4)
    c.setFont("Vazir", 14)
    c.drawString(80, 100, "53")
    c.drawString(76, 102, "53")
    # body text so the page takes the text branch (not the OCR branch)
    c.setFont("Vazir", 12)
    c.drawRightString(W - 50, H - 100,
                      visual("این بند متن بدنه است تا صفحه متن‌دار باشد."))
    c.showPage()
    c.save()
    result = extract_file(out, tmp_path)
    text = _page_text(result, 1)
    assert "۵۳۵۳" not in text and "5353" not in text, text
    assert text.count("۵۳") + text.count("53") == 1, text


def _pdf_with_vector_chart(tmp_path: Path) -> Path:
    """A vector bar chart: 3 filled bars + axes + a grid of ruling
    lines (the grid is what pdfplumber mistakes for a table), axis
    tick labels to the left and month names below."""
    font = get_font()
    pdfmetrics.registerFont(TTFont("Vazir", str(font)))
    W, H = A4
    out = tmp_path / "chart.pdf"
    c = canvas.Canvas(str(out), pagesize=A4)
    # chart frame: x 80-480, y 400-600 (reportlab bottom-up)
    c.setStrokeColorRGB(0, 0, 0)
    c.setLineWidth(1)
    c.line(80, 400, 480, 400)  # x axis
    c.line(80, 400, 80, 600)   # y axis
    # gridlines: 4 horizontal + 3 vertical
    for y in (450, 500, 550, 600):
        c.line(80, y, 480, y)
    for x in (180, 280, 380):
        c.line(x, 400, x, 600)
    # 3 filled bars
    for x, h, rgb in ((110, 90, (0.05, 0.3, 0.23)),
                      (210, 150, (0.77, 0.63, 0.36)),
                      (310, 60, (0.85, 0.55, 0.55))):
        c.setFillColorRGB(*rgb)
        c.rect(x, 400, 70, h, stroke=0, fill=1)
    # tick labels left of the y axis, month names below the x axis
    c.setFillColorRGB(0, 0, 0)
    c.setFont("Vazir", 10)
    for y, label in ((450, "۱۰"), (500, "۲۰"), (550, "۳۰"), (600, "۴۰")):
        c.drawRightString(72, y - 3, visual(label))
    for x, label in ((145, "فروردین"), (245, "اردیبهشت"), (345, "خرداد")):
        c.drawCentredString(x, 382, visual(label))
    # body paragraph well below the chart
    c.setFont("Vazir", 12)
    c.drawRightString(W - 50, 300, visual("این یک بند متن زیر نمودار است."))
    c.showPage()
    c.save()
    return out


def test_vector_chart_renders_not_phantom_table(tmp_path):
    """The chart's gridlines must not become a phantom table, and the
    chart itself must render as a vector image (the old code vetoed
    the render whenever a table bbox overlapped the chart)."""
    result = extract_file(_pdf_with_vector_chart(tmp_path), tmp_path)
    stats = result["stats"]
    assert stats["tables"] == 0, stats
    images = [b for b in result["pages"][0]["blocks"]
              if b.get("type") == "image"]
    assert images, "no image block on the chart page"
    assert any(b.get("vector") for b in images), images
    # the chart's own graphics are in the image; its labels are
    # overlays on it, not scattered flow paragraphs
    vector_id = next(b["image_id"] for b in images if b.get("vector"))
    overlays = [b for b in result["pages"][0]["blocks"]
                if b.get("overlay_on") == vector_id]
    overlay_texts = {b["text"] for b in overlays}
    assert {"۱۰", "۲۰", "۳۰", "۴۰"} <= overlay_texts, overlay_texts
    assert {"فروردین", "اردیبهشت", "خرداد"} <= overlay_texts, overlay_texts
    flow = [b["text"] for b in result["pages"][0]["blocks"]
            if b.get("type") in ("text", "heading")
            and not b.get("overlay_on")]
    for label in ("۱۰", "۲۰", "۳۰", "۴۰", "فروردین", "اردیبهشت", "خرداد"):
        assert label not in flow, flow


def _pdf_with_image_labels(tmp_path: Path) -> Path:
    """A raster chart image with short labels drawn on top of it
    (like the map numbers (۱)…(۹) on the book's page 24)."""
    font = get_font()
    pdfmetrics.registerFont(TTFont("Vazir", str(font)))
    W, H = A4
    out = tmp_path / "labels.pdf"
    c = canvas.Canvas(str(out), pagesize=A4)
    c.drawImage(str(SAMPLES / "chart.jpg"), 80, 120, width=360, height=195)
    c.setFont("Helvetica", 12)
    # inside the image rect (reportlab y 120-315, x 80-440)
    c.drawString(150, 280, "(1)")
    c.drawString(250, 200, "(2)")
    c.drawString(350, 150, "(3)")
    c.setFont("Vazir", 12)
    c.drawRightString(W - 50, H - 80,
                      visual("متن اصلی صفحه بالای تصویر است."))
    c.showPage()
    c.save()
    return out


def test_image_labels_become_overlays(tmp_path):
    """Labels sitting on an image are attached to it (overlay_on) and
    rendered as an SVG overlay in book.html — not as full-width flow
    paragraphs with huge gaps."""
    result = extract_file(_pdf_with_image_labels(tmp_path), tmp_path)
    page = result["pages"][0]
    image_id = next(b["image_id"] for b in page["blocks"]
                    if b.get("type") == "image")
    overlays = [b for b in page["blocks"] if b.get("overlay_on")]
    assert overlays, "no labels attached to the image"
    assert all(b["overlay_on"] == image_id for b in overlays)
    assert {"(۱)", "(۲)", "(۳)"} <= {b["text"] for b in overlays}, overlays
    flow = [b["text"] for b in page["blocks"]
            if b.get("type") in ("text", "heading")
            and not b.get("overlay_on")]
    for label in ("(۱)", "(۲)", "(۳)"):
        assert label not in flow, flow
    html_doc = render_book_html(result)
    assert 'class="lbls"' in html_doc
    # each label appears once (in the SVG overlay), not twice
    # (overlay + flow paragraph)
    for label in ("(۱)", "(۲)", "(۳)"):
        assert html_doc.count(label) == 1, label


def test_docx_persian_runs_use_tahoma(tmp_path):
    """Persian runs must be set in Tahoma (common on Windows Word),
    not Vazirmatn — Word falls back from Vazirmatn to Times New Roman,
    which has no Persian digits."""
    assert DOCX_FONT == "Tahoma"
    result = extract_file(SAMPLES / "sample_fa.pdf", tmp_path)
    docx_path = write_document_docx(result, tmp_path)
    doc = Document(str(docx_path))
    runs = [r for p in doc.paragraphs for r in p.runs if r.text.strip()]
    runs += [r for t in doc.tables for row in t.rows for cell in row.cells
             for p in cell.paragraphs for r in p.runs if r.text.strip()]
    assert runs, "no runs with text in the docx"
    for run in runs:
        assert run.font.name == "Tahoma", \
            f"run {run.text[:30]!r} uses {run.font.name!r}"
    assert doc.styles["Normal"].font.name == "Tahoma"

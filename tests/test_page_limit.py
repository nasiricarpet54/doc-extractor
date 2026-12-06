"""Regression: PDFs above the old 500-page cap must extract.

The old hard cap (500 pages) refused large textbooks outright. The cap
is now MAX_PDF_PAGES (2000); a 501-page book — just above the old
limit — must be accepted and extract all of its pages. Pages alternate
Persian / Latin so both scripts are covered.
"""

from __future__ import annotations

from pathlib import Path

from reportlab.lib.pagesizes import A4
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen import canvas

from app.extract import extract_file
from app.extract.pdf import MAX_PDF_PAGES
from tests.make_samples import get_font, visual

FA_LINE = "این یک صفحهٔ نمونه از یک کتاب درسی بزرگ است که برای آزمون حد صفحه ساخته شده است."
EN_LINE = "This is a sample page from a large textbook built to test the page limit."


def _big_pdf(tmp_path: Path, n_pages: int) -> Path:
    font = get_font()
    pdfmetrics.registerFont(TTFont("Vazir", str(font)))
    w, h = A4
    out = tmp_path / f"big_{n_pages}.pdf"
    c = canvas.Canvas(str(out), pagesize=A4)
    for pno in range(1, n_pages + 1):
        if pno % 2 == 1:
            c.setFont("Vazir", 14)
            c.drawRightString(w - 50, h - 100, visual("فصل نمونه — درس"))
            c.setFont("Vazir", 12)
            c.drawRightString(w - 50, h - 140, visual(FA_LINE))
        else:
            c.setFont("Helvetica", 14)
            c.drawString(50, h - 100, "Sample chapter - lesson")
            c.setFont("Helvetica", 12)
            c.drawString(50, h - 140, EN_LINE)
        c.showPage()
    c.save()
    return out


def test_501_page_pdf_is_accepted(tmp_path):
    """Just above the old 500-page cap: must extract, not raise."""
    assert MAX_PDF_PAGES >= 2000
    result = extract_file(_big_pdf(tmp_path, 501), tmp_path)
    assert len(result["pages"]) == 501
    assert result["stats"]["pages"] == 501
    assert result["stats"]["words"] > 0

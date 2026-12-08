"""DOCX output tests: python-docx round-trip — paragraphs, styles,
images and real Word tables."""

from __future__ import annotations

from docx import Document
from docx.enum.text import WD_ALIGN_PARAGRAPH

from app.extract import extract_file
from app.render_docx import write_document_docx
from tests.make_samples import FA_PARA1, FA_TITLE, SAMPLES


def test_docx_round_trip(tmp_path):
    result = extract_file(SAMPLES / "sample_fa.pdf", tmp_path)
    docx_path = write_document_docx(result, tmp_path)
    assert docx_path.exists()
    doc = Document(str(docx_path))
    texts = [p.text for p in doc.paragraphs]
    # the docx writes one paragraph per line, so squash whitespace for
    # comparison; the sample PDF is drawn with get_display, which drops
    # ZWNJ — compare against the ZWNJ-stripped originals (see test_extract.py)
    joined = " ".join("\n".join(texts).split())
    assert " ".join(FA_TITLE.replace("\u200c", "").split()) in joined
    assert " ".join(FA_PARA1.replace("\u200c", "").split()) in joined
    # real Word tables, not text
    assert len(doc.tables) >= 1
    cells = [c.text for t in doc.tables for r in t.rows for c in r.cells]
    for cell in ("علی", "تهران", "۹۵"):
        assert cell in cells, f"table cell missing: {cell}"
    # images inline in reading order
    shapes = doc.inline_shapes
    assert len(shapes) >= 1, "no inline images in docx"
    # a Persian paragraph is justified/right, never left
    for para in doc.paragraphs:
        if "مطالعات" in para.text and para.alignment is not None:
            assert para.alignment in (WD_ALIGN_PARAGRAPH.JUSTIFY,
                                      WD_ALIGN_PARAGRAPH.RIGHT,
                                      WD_ALIGN_PARAGRAPH.CENTER), \
                f"Persian para left-aligned: {para.alignment}"


def test_docx_cmyk_images(tmp_path):
    """CMYK JPEGs (the book has 324) must convert and embed, not be skipped."""
    from PIL import Image
    from app.render_docx import _convert_for_docx
    cmyk = Image.new("CMYK", (100, 100), (0, 100, 100, 0))
    src = tmp_path / "cmyk.jpg"
    cmyk.save(src, "JPEG")
    out = _convert_for_docx(src, tmp_path, "img_cmyk")
    assert out is not None and out.exists()
    assert Image.open(out).mode == "RGB"


def test_docx_bold_normal_fasl_lines_are_headings(tmp_path):
    """Word books that never used a Heading style: bold, larger فصل
    lines are still headings — chapters split and pages break there."""
    from docx.shared import Pt

    from app.concepts import split_chapters

    doc = Document()
    doc.add_paragraph("فناوری مراقبت ناخن", style="Title")
    for title in ("فصل اول: بهداشت فردی", "فصل دوم: پوست"):
        p = doc.add_paragraph(style="Normal")
        r = p.add_run(title)
        r.bold = True
        r.font.size = Pt(16)
        doc.add_paragraph("متن آموزشی درباره مراقبت و اصلاح ناخن. " * 12)
    src = tmp_path / "book.docx"
    doc.save(str(src))
    result = extract_file(src, tmp_path)
    assert len(result["pages"]) == 2
    assert result["pages"][1]["blocks"][0]["text"] == "فصل دوم: پوست"
    chapters = split_chapters(result)
    assert [c["title"] for c in chapters] == [
        "فصل اول: بهداشت فردی", "فصل دوم: پوست"]


def test_docx_dars_and_numbered_headings_split(tmp_path):
    """درس and numbered Heading 1 lines split chapters and pages."""
    from app.concepts import split_chapters

    for titles in (["درس اول: آشنایی", "درس دوم: بهداشت"],
                   ["۱. آشنایی با ناخن", "۲. بهداشت و ایمنی"]):
        doc = Document()
        doc.add_paragraph("کتاب", style="Title")
        for title in titles:
            doc.add_heading(title, level=1)
            doc.add_paragraph("متن آموزشی. " * 30)
        src = tmp_path / "book.docx"
        doc.save(str(src))
        result = extract_file(src, tmp_path)
        assert len(result["pages"]) == 2
        chapters = split_chapters(result)
        assert [c["title"] for c in chapters] == titles

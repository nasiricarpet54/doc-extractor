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

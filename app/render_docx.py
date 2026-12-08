"""Render the extracted book as a Word document (document.docx).

Built with python-docx from the SAME extracted JSON (single source of
truth): paragraphs with the preserved styles (font size, bold/italic,
color, alignment, RTL direction), images inline in reading order at
original quality (python-docx embeds the file bytes as-is, no
recompression), real Word tables, and a page break between book pages.
Persian paragraphs are justified (multi-line) or right-aligned, Latin
paragraphs justified or left-aligned — never the other side.
"""

from __future__ import annotations

from pathlib import Path

from docx import Document
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Inches, Pt

from app.extract.common import (detect_lang, fix_align_for_lang,
                                fix_align_side_only)

_ALIGN_MAP = {
    "left": WD_ALIGN_PARAGRAPH.LEFT,
    "right": WD_ALIGN_PARAGRAPH.RIGHT,
    "center": WD_ALIGN_PARAGRAPH.CENTER,
    "justify": WD_ALIGN_PARAGRAPH.JUSTIFY,
}

# a Word page is 8.5in wide with 1in margins: an image never exceeds 6.5in
MAX_IMAGE_WIDTH_IN = 6.5
# Tahoma, not Vazirmatn: Word on Windows has no webfont to fetch, and a
# missing font falls back to Times New Roman — which lacks Persian digits
# (۰ becomes a bullet, ۷ misrenders) — while Tahoma ships with every
# Windows Word install and covers Persian letters and digits fully.
FONT = "Tahoma"


def _set_bidi(paragraph) -> None:
    """Mark a paragraph right-to-left (complex-script paragraph)."""
    pPr = paragraph._p.get_or_add_pPr()
    bidi = OxmlElement("w:bidi")
    bidi.set(qn("w:val"), "1")
    pPr.append(bidi)


def _set_cs_font(run, name: str = FONT) -> None:
    """Set the complex-script (Arabic/Persian) font of a run, so
    Persian text does not fall back to a Latin font in Word."""
    rPr = run._r.get_or_add_rPr()
    rFonts = rPr.find(qn("w:rFonts"))
    if rFonts is None:
        rFonts = OxmlElement("w:rFonts")
        rPr.append(rFonts)
    rFonts.set(qn("w:cs"), name)
    rFonts.set(qn("w:ascii"), name)
    rFonts.set(qn("w:hAnsi"), name)


def _apply_style(paragraph, style: dict, lang: str, multiline: bool,
                 heading: bool = False) -> None:
    """Apply a Style dict to a paragraph (alignment + spacing)."""
    if not style:
        style = {}
    if heading:
        align = style.get("align") or ("center" if lang == "fa" else "left")
    else:
        align = fix_align_for_lang(style.get("align") or "left", lang,
                                   multiline)
    paragraph.alignment = _ALIGN_MAP.get(align, WD_ALIGN_PARAGRAPH.RIGHT
                                         if lang == "fa"
                                         else WD_ALIGN_PARAGRAPH.LEFT)
    if lang == "fa":
        _set_bidi(paragraph)
    lh = style.get("line_height")
    if lh:
        try:
            paragraph.paragraph_format.line_spacing = float(lh)
        except (TypeError, ValueError):
            pass
    sb = style.get("space_before") or 0
    sa = style.get("space_after") or 0
    if sb:
        paragraph.paragraph_format.space_before = Pt(min(float(sb), 36))
    if sa:
        paragraph.paragraph_format.space_after = Pt(min(float(sa), 36))


def _apply_run(run, style: dict, lang: str) -> None:
    """Apply a Style dict to a run (size, bold, italic, color, font)."""
    if not style:
        style = {}
    run.font.name = FONT
    _set_cs_font(run)
    fs = style.get("font_size")
    if fs:
        try:
            run.font.size = Pt(max(8, min(36, float(fs))))
        except (TypeError, ValueError):
            pass
    if style.get("bold"):
        run.bold = True
    if style.get("italic"):
        run.italic = True
    color = style.get("color")
    if color:
        try:
            run.font.color.rgb = _hex_to_rgb(color)
        except (TypeError, ValueError):
            pass
    # complex-script runs need the rtl flag so Word shapes them RTL
    if lang == "fa":
        rPr = run._r.get_or_add_rPr()
        rtl = OxmlElement("w:rtl")
        rtl.set(qn("w:val"), "1")
        rPr.append(rtl)


def _hex_to_rgb(color: str):
    from docx.shared import RGBColor
    c = color.lstrip("#")
    if len(c) == 3:
        c = "".join(ch * 2 for ch in c)
    return RGBColor(int(c[0:2], 16), int(c[2:4], 16), int(c[4:6], 16))


def _add_text_paragraph(doc, text: str, style: dict, lang: str,
                       multiline: bool, heading: bool = False,
                       level: int = 1):
    """One paragraph for a text block. Line breaks inside the block
    become real Word line breaks (not separate paragraphs)."""
    if heading:
        p = doc.add_heading(level=min(3, max(1, level)))
    else:
        p = doc.add_paragraph()
    _apply_style(p, style, lang, multiline, heading=heading)
    lines = text.split("\n")
    for i, line in enumerate(lines):
        if i > 0:
            p.add_run().add_break()
        if line:
            _apply_run(p.add_run(line), style, lang)
    return p


def _add_text_block(doc, b: dict) -> None:
    """A text block: one paragraph per line when the lines carry
    different styles (so each line keeps its own alignment/size),
    otherwise a single paragraph with line breaks."""
    lang = b.get("lang") or detect_lang(b.get("text", ""))
    lines = b.get("lines")
    if lines and len(lines) > 1:
        styles = [ln.get("style") or {} for ln in lines]
        varied = any(
            (s.get("align") != styles[0].get("align")
             or s.get("font_size") != styles[0].get("font_size")
             or s.get("bold") != styles[0].get("bold"))
            for s in styles[1:])
        if varied:
            for ln in lines:
                ln_style = dict(ln.get("style") or {})
                ln_style["align"] = fix_align_side_only(
                    ln_style.get("align") or "left", lang)
                _add_text_paragraph(doc, ln.get("text", ""), ln_style,
                                    lang, multiline=False)
            return
    text = b.get("text", "")
    if not text.strip():
        return
    if b.get("notice"):
        # a page that yielded no text: the Persian notice, distinct
        p = doc.add_paragraph()
        p.alignment = WD_ALIGN_PARAGRAPH.CENTER
        _set_bidi(p)
        run = p.add_run(text)
        run.bold = True
        run.font.size = Pt(13)
        run.font.name = FONT
        _set_cs_font(run)
        return
    _add_text_paragraph(doc, text, b.get("style") or {}, lang,
                        multiline="\n" in text)


def _add_code_block(doc, b: dict) -> None:
    """A code block: one paragraph per line, monospace font, LTR,
    kept verbatim (indentation is content)."""
    for line in (b.get("text", "") or "").split("\n"):
        p = doc.add_paragraph()
        p.paragraph_format.space_before = Pt(0)
        p.paragraph_format.space_after = Pt(0)
        p.paragraph_format.left_indent = Inches(0.15)
        run = p.add_run(line if line else " ")
        run.font.name = "Consolas"
        run.font.size = Pt(10)


def _add_table(doc, b: dict) -> None:
    rows = b.get("rows") or []
    if not rows or not rows[0]:
        return
    table = doc.add_table(rows=0, cols=len(rows[0]))
    table.style = "Table Grid"
    # RTL tables read right-to-left
    tblPr = table._tbl.tblPr
    bidi = OxmlElement("w:bidiVisual")
    bidi.set(qn("w:val"), "1")
    tblPr.append(bidi)
    for r in rows:
        cells = table.add_row().cells
        for i, text in enumerate(r):
            if i >= len(cells):
                break
            cell = cells[i]
            cell.text = ""
            lang = detect_lang(text)
            p = cell.paragraphs[0]
            p.alignment = (WD_ALIGN_PARAGRAPH.RIGHT if lang == "fa"
                           else WD_ALIGN_PARAGRAPH.LEFT)
            if lang == "fa":
                _set_bidi(p)
            run = p.add_run(text)
            run.font.name = FONT
            _set_cs_font(run)


def _convert_for_docx(path: Path, job_dir: Path, image_id: str) -> Path | None:
    """Convert an image python-docx cannot parse to a standard RGB
    JPEG (notably Adobe CMYK JPEGs, which carry no JFIF header and
    python-docx rejects outright). Quality 95, visually identical;
    used only as a fallback — standard images are embedded as-is."""
    try:
        from PIL import Image
        out_dir = job_dir / "docx_images"
        out_dir.mkdir(exist_ok=True)
        out = out_dir / f"{image_id}.jpg"
        if out.exists():
            return out
        img = Image.open(path)
        if img.mode != "RGB":
            img = img.convert("RGB")
        img.save(out, "JPEG", quality=95, optimize=True)
        return out
    except Exception:
        return None


def _add_image(doc, b: dict, img_by_id: dict, job_dir: Path) -> None:
    img_id = b.get("image_id")
    if not img_id or img_id not in img_by_id:
        return
    rec = img_by_id[img_id]
    path = job_dir / "images" / rec["filename"]
    if not path.exists():
        return
    # the rendered width in the PDF (points) -> inches, capped at the
    # printable width; the file bytes are embedded as-is (no recompression)
    bbox = b.get("bbox") or []
    width_in = MAX_IMAGE_WIDTH_IN
    if len(bbox) >= 4 and bbox[2] > bbox[0]:
        width_in = min((bbox[2] - bbox[0]) / 72.0, MAX_IMAGE_WIDTH_IN)
    width = Inches(max(0.5, width_in))
    try:
        doc.add_picture(str(path), width=width)
    except Exception:
        converted = _convert_for_docx(path, job_dir, img_id)
        if converted is None:
            return
        try:
            doc.add_picture(str(converted), width=width)
        except Exception:
            return
    # centre the picture's paragraph (pictures are not text)
    doc.paragraphs[-1].alignment = WD_ALIGN_PARAGRAPH.CENTER


def write_document_docx(result: dict, job_dir: Path) -> Path:
    """Build document.docx from an extraction result and save it in
    the job folder. Returns the docx path."""
    doc = Document()
    # base font for the whole document
    normal = doc.styles["Normal"]
    normal.font.name = FONT
    normal.font.size = Pt(12)
    rPr = normal.element.get_or_add_rPr()
    rFonts = rPr.find(qn("w:rFonts"))
    if rFonts is None:
        rFonts = OxmlElement("w:rFonts")
        rPr.append(rFonts)
    rFonts.set(qn("w:cs"), FONT)

    img_by_id = {im["id"]: im for im in result.get("images", [])}
    pages = result.get("pages", [])
    for pi, page in enumerate(pages):
        if pi > 0:
            doc.add_page_break()
        for b in page.get("blocks", []):
            t = b.get("type")
            if t == "heading":
                lang = b.get("lang") or detect_lang(b.get("text", ""))
                _add_text_paragraph(doc, b.get("text", ""),
                                    b.get("style") or {}, lang,
                                    multiline=False, heading=True,
                                    level=int(b.get("level") or 1))
            elif t == "text":
                _add_text_block(doc, b)
            elif t == "code":
                _add_code_block(doc, b)
            elif t == "table":
                _add_table(doc, b)
            elif t == "image":
                _add_image(doc, b, img_by_id, job_dir)
    p = job_dir / "document.docx"
    doc.save(str(p))
    return p

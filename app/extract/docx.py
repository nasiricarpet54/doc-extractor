"""DOCX extraction with python-docx.

Walks the document body in order (paragraphs and tables interleaved),
detects headings from paragraph styles, extracts tables as row/cell grids
and embedded images as files.
"""

from __future__ import annotations

import re
from pathlib import Path

from docx import Document
from docx.document import Document as DocxDocument
from docx.oxml.ns import qn
from docx.table import Table
from docx.text.paragraph import Paragraph

from .common import (clean_text, count_words, detect_lang, make_style,
                     normalize_text)
from .paginate import paginate_blocks

NS = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}

_ALIGN_MAP = {0: "left", 1: "center", 2: "right", 3: "justify", 4: "justify"}


def _paragraph_style(p: Paragraph, text: str) -> dict:
    """Style from Word's own formatting: alignment, runs, spacing."""
    al = p.alignment
    align = _ALIGN_MAP.get(al.value) if al is not None else None
    if align is None:
        align = "right" if detect_lang(text) == "fa" else "left"
    bold = any(r.bold for r in p.runs)
    italic = any(r.italic for r in p.runs)
    sizes = [r.font.size.pt for r in p.runs if r.font.size is not None]
    font_size = max(set(sizes), key=sizes.count) if sizes else None
    colors = []
    for r in p.runs:
        try:
            rgb = r.font.color.rgb if r.font.color is not None else None
        except Exception:
            rgb = None
        if rgb is not None:
            colors.append("#" + str(rgb).lower())
    color = max(set(colors), key=colors.count) if colors else None
    fmt = p.paragraph_format
    sb = fmt.space_before.pt if fmt.space_before is not None else 0.0
    sa = fmt.space_after.pt if fmt.space_after is not None else 0.0
    line_height = None
    ls = fmt.line_spacing
    if isinstance(ls, float):
        line_height = ls
    elif ls is not None and font_size:
        try:
            line_height = round(ls.pt / font_size, 2)
        except Exception:
            line_height = None
    return make_style(font_size=font_size, bold=bold, italic=italic,
                      color=color, align=align, line_height=line_height,
                      space_before=sb, space_after=sa)


def _iter_body(doc: DocxDocument):
    body = doc.element.body
    for child in body.iterchildren():
        if child.tag.endswith("}p"):
            yield Paragraph(child, doc)
        elif child.tag.endswith("}tbl"):
            yield Table(child, doc)


def _heading_level(style_name: str) -> int | None:
    m = re.match(r"Heading\s*(\d+)", style_name or "", re.IGNORECASE)
    if m:
        return max(1, min(6, int(m.group(1))))
    if (style_name or "").lower() in ("title",):
        return 1
    return None


def _para_page_break_before(p: Paragraph) -> bool:
    """Explicit Word page break: ``w:br type="page"`` inside the
    paragraph, or ``w:pageBreakBefore`` on its properties. A cached
    ``w:lastRenderedPageBreak`` is NOT one — Word re-flows it."""
    p_el = p._p
    p_pr = p_el.pPr
    if p_pr is not None and p_pr.find(qn("w:pageBreakBefore")) is not None:
        return True
    for br in p_el.iter():
        if br.tag.endswith("}br") and br.get(qn("w:type")) == "page":
            return True
    return False


def extract_docx(path: Path, out_dir: Path, progress_cb=None) -> dict:
    images_dir = out_dir / "images"
    images_dir.mkdir(parents=True, exist_ok=True)
    doc = Document(str(path))

    # embedded images, in document order (blip elements)
    img_blobs: list[tuple[str, bytes]] = []
    seen: set[str] = set()
    for blip in doc.element.body.iter():
        if not blip.tag.endswith("}blip"):
            continue
        rid = blip.get("{http://schemas.openxmlformats.org/officeDocument/2006/relationships}embed")
        if not rid or rid in seen:
            continue
        seen.add(rid)
        try:
            part = doc.part.related_parts[rid]
        except KeyError:
            continue
        if "image" in (part.content_type or ""):
            ext = part.content_type.split("/")[-1].replace("jpeg", "jpg")
            img_blobs.append((ext, part.blob))
    images: list[dict] = []
    for i, (ext, blob) in enumerate(img_blobs, 1):
        name = f"img_{i:03d}.{ext}"
        (images_dir / name).write_bytes(blob)
        images.append({"id": f"img_{i:03d}", "filename": name, "page": 1,
                       "width": None, "height": None,
                       "format": ext, "original": True, "bytes": len(blob)})

    blocks: list[dict] = []
    total_words = 0
    total_tables = 0
    img_idx = 0
    # An empty paragraph holding only a page break still breaks the page:
    # remember it for the next real block.
    pending_break = False
    for el in _iter_body(doc):
        if isinstance(el, Paragraph):
            has_break = _para_page_break_before(el)
            text = clean_text(normalize_text(el.text))
            if not text:
                if has_break:
                    pending_break = True
                continue
            # image anchored in this paragraph?
            has_img = any(n.tag.endswith("}blip") for n in el._p.iter())
            level = _heading_level(el.style.name if el.style else "")
            if level:
                blk: dict = {"type": "heading", "level": level, "text": text,
                             "lang": detect_lang(text),
                             "style": _paragraph_style(el, text)}
            else:
                blk = {"type": "text", "text": text, "lang": detect_lang(text),
                       "style": _paragraph_style(el, text)}
                total_words += count_words(text)
            if has_break or pending_break:
                blk["page_break_before"] = True
            pending_break = False
            blocks.append(blk)
            if has_img and img_idx < len(images):
                img_idx += 1
                im = images[img_idx - 1]
                blocks.append({"type": "image", "image_id": im["id"]})
        elif isinstance(el, Table):
            total_tables += 1
            rows = []
            for row in el.rows:
                rows.append([clean_text(normalize_text(c.text)) for c in row.cells])
            rows = [r for r in rows if any(c.strip() for c in r)]
            if rows:
                blocks.append({"type": "table", "rows": rows})
                total_words += sum(count_words(c) for r in rows for c in r)
    if progress_cb:
        progress_cb(1, 1)
    # Logical pagination (Phase 2.1): explicit breaks, chapter
    # boundaries, ~2800-char budget — block-level only, never mid-text.
    pages = paginate_blocks(blocks)
    # Images live on the page their block lands on (not always page 1).
    image_page = {}
    for page in pages:
        for b in page["blocks"]:
            if b.get("type") == "image" and b.get("image_id"):
                image_page[b["image_id"]] = page["page"]
    for im in images:
        if im["id"] in image_page:
            im["page"] = image_page[im["id"]]
    return {
        "filename": path.name, "filetype": "docx",
        "pages": pages,
        "images": images,
        "stats": {"pages": len(pages), "words": total_words,
                  "images": len(images), "tables": total_tables},
    }

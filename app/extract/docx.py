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

from .common import (clean_text, count_words, detect_lang, is_mono_font,
                     make_style, normalize_text)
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


def _fa_digits_to_latin(text: str) -> str:
    out = []
    for ch in text or "":
        if ch in "۰۱۲۳۴۵۶۷۸۹":
            out.append(str("۰۱۲۳۴۵۶۷۸۹".index(ch)))
        elif ch in "٠١٢٣٤٥٦٧٨٩":
            out.append(str("٠١٢٣٤٥٦٧٨٩".index(ch)))
        elif ch.isdigit():
            out.append(ch)
    return "".join(out)


def _heading_level(style_name: str) -> int | None:
    m = re.match(r"Heading\s*(\d+)", style_name or "", re.IGNORECASE)
    if m:
        return max(1, min(6, int(m.group(1))))
    if (style_name or "").lower() in ("title",):
        return 1
    # Persian style names («عنوان ۱», «سرفصل», «تیتر ۲» ...)
    m = re.match(r"^(عنوان|سرفصل|تیتر|سربرگ)\s*([۰-۹٠-٩0-9]+)?\s*$",
                 (style_name or "").strip())
    if m:
        if m.group(2):
            try:
                return max(1, min(6, int(_fa_digits_to_latin(m.group(2)))))
            except ValueError:
                return 1
        return 1
    return None


def _looks_like_chapter(text: str) -> bool:
    """«فصل/درس/بخش X» with a valid token, or a numbered heading —
    the lines that must open a new reader page."""
    from app.exam_bundle import chapter_kind_token
    if chapter_kind_token(text):
        return True
    return bool(re.match(r"^[۰-۹٠-٩0-9]+\s*[.\)\-–—]\s*\S+",
                         (text or "").strip()))


def _body_font_size(doc: DocxDocument) -> float | None:
    """The modal run font size of ordinary body paragraphs — the
    baseline visual headings are measured against. Only long,
    non-bold paragraphs count: short bold lines are the very
    headings being measured, and counting them would raise the
    baseline to the heading size."""
    from collections import Counter
    sizes: Counter = Counter()
    for p in doc.paragraphs:
        text = p.text.strip()
        if not text or len(text.split()) <= 12:
            continue
        if _heading_level((p.style.name if p.style else "") or "") is not None:
            continue
        try:
            if p.style is not None and p.style.font.bold:
                continue
        except Exception:
            pass
        for r in p.runs:
            if r.bold:
                continue
            if r.font.size is not None and r.text.strip():
                sizes[round(r.font.size.pt, 1)] += 1
    if not sizes:
        return None
    return sizes.most_common(1)[0][0]


def _visual_heading_level(p: Paragraph, text: str,
                          body_size: float | None) -> int | None:
    """A paragraph Word never styled as a heading that still looks
    like one: bold, short, no trailing sentence punctuation, and
    clearly larger than the body text. Chapter-like lines are level 1
    (the reader breaks the page there, and the TOC detector sees
    them); other visual headings are level 2. Returns None when it
    is ordinary body text."""
    if len(text.split()) > 12 or len(text) > 80:
        return None
    if text.rstrip().endswith((".", "。", ":", "؛", "؟", "!", "…")):
        return None
    runs = [r for r in p.runs if r.text.strip()]
    if not runs:
        return None
    total = sum(len(r.text) for r in runs)
    try:
        style_bold = bool(p.style.font.bold) if p.style is not None else False
    except Exception:
        style_bold = False
    bold = total if style_bold else sum(len(r.text) for r in runs if r.bold)
    if total <= 0 or bold < 0.5 * total:
        return None
    sizes = [r.font.size.pt for r in runs if r.font.size is not None]
    if not sizes:
        return None
    size = max(sizes)
    if body_size is not None:
        if size < body_size + 2:
            return None
    elif size < 14:
        return None
    return 1 if _looks_like_chapter(text) else 2


def _is_code_paragraph(p: Paragraph) -> bool:
    """A Word code-listing line: a 'Code'/'Preformatted' paragraph
    style, or (nearly) all its run text in a monospace font.

    The style name is matched on whole words ('Code', 'Code Block',
    'HTML Code') — a style called 'Barcode' must NOT match. Runs
    without an explicit font inherit the paragraph style's font.
    """
    try:
        style_name = (p.style.name if p.style else "") or ""
    except Exception:
        style_name = ""
    words = re.split(r"[\s\-_]+", style_name.strip().lower())
    if any(w == "code" or w.startswith("code") for w in words):
        return True
    if "preformatted" in style_name.lower() or \
            style_name.strip().lower() == "pre":
        return True
    try:
        style_font = p.style.font.name if p.style is not None else None
    except Exception:
        style_font = None
    mono = total = 0
    for r in p.runs:
        t = r.text or ""
        if not t.strip():
            continue
        try:
            fname = r.font.name
        except Exception:
            fname = None
        if not fname:
            fname = style_font
        total += len(t)
        if is_mono_font(fname):
            mono += len(t)
    return total > 0 and mono >= 0.7 * total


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
    # Visual headings are measured against the body font size.
    body_size = _body_font_size(doc)
    # An empty paragraph holding only a page break still breaks the page:
    # remember it for the next real block.
    pending_break = False
    # Consecutive code paragraphs merge into ONE code block (a Word
    # listing is one paragraph per line); the text is RAW, so
    # indentation survives. Words still count: the same paragraphs
    # used to be plain text blocks, so stats do not change.
    code_lines: list[str] = []
    code_break = False

    def flush_code():
        nonlocal total_words, code_lines, code_break
        if not code_lines:
            return
        while code_lines and not code_lines[-1].strip():
            code_lines.pop()
        if code_lines:
            text = "\n".join(code_lines)
            blk: dict = {"type": "code", "text": text, "lang": "en"}
            if code_break:
                blk["page_break_before"] = True
            blocks.append(blk)
            total_words += count_words(text)
        code_lines = []
        code_break = False

    for el in _iter_body(doc):
        if isinstance(el, Paragraph):
            has_break = _para_page_break_before(el)
            # image anchored in this paragraph?
            has_img = any(n.tag.endswith("}blip") for n in el._p.iter())
            if _is_code_paragraph(el) and not has_img:
                if (has_break or pending_break) and code_lines:
                    flush_code()
                if has_break or pending_break:
                    code_break = True
                pending_break = False
                code_lines.append((el.text or "").replace("\r", ""))
                continue
            flush_code()
            text = clean_text(normalize_text(el.text))
            if not text:
                if has_break:
                    pending_break = True
                continue
            level = _heading_level(el.style.name if el.style else "")
            if level is None:
                # Word never styled it as a heading, but it looks like
                # one (bold, short, clearly larger than the body).
                level = _visual_heading_level(el, text, body_size)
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
            flush_code()
            total_tables += 1
            rows = []
            for row in el.rows:
                rows.append([clean_text(normalize_text(c.text)) for c in row.cells])
            rows = [r for r in rows if any(c.strip() for c in r)]
            if rows:
                blocks.append({"type": "table", "rows": rows})
                total_words += sum(count_words(c) for r in rows for c in r)
    flush_code()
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

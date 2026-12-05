"""PDF extraction with PyMuPDF (+ pdfplumber for tables, Tesseract for scans).

Design (v1, updated for the book-rebuild requirements):
- STRICT PAGINATION: every block lives under exactly one page, pages in
  order, nothing merged across pages.
- IMAGES at ORIGINAL BYTES: embedded rasters are saved with
  doc.extract_image() — no recompression, no JPEG->PNG inflation. The same
  xref reused on several pages is saved once and referenced from each page.
  Transparency masks (smask), stencil/mask-only objects and tiny decoration
  fragments are NOT emitted as images. Non-browser formats (JBIG2, JPEG2000)
  are converted to PNG (noted as original:false) so they stay viewable.
- PERSIAN NORMALIZATION: extracted text is normalized to clean logical-order
  Unicode (NFKC, presentation forms -> standard letters, tatweel stripped,
  Arabic Yeh/Kaf -> Persian forms). Lines stored in visual order (signature:
  presentation forms in the raw text) are inverted back to logical order.
- TABLES: pdfplumber (layout-based, works on vector lines + text) gives the
  table GEOMETRY only; cell text is rebuilt from the position-corrected
  rawdict lines, because pdfminer cell text mixes logical and visual order
  within one table. Single-column "tables" (bordered text boxes) are dropped,
  and RTL table rows are reversed to logical (right-to-left) order.
- SCANNED PAGES: a page with < 20 chars of extractable text is rendered at
  300 DPI, OCR'd (Tesseract fas+eng, blocks marked ocr:true) and the render
  itself is saved as an efficient JPEG so the page image is not lost.
"""

from __future__ import annotations

import re
import subprocess
import tempfile
import unicodedata
from pathlib import Path

import pymupdf

from .common import (ARABIC_LETTER, clean_text, count_words, detect_align,
                     detect_lang, make_style, normalize_persian_text,
                     normalize_text, paragraph_align, rgb_int_to_hex,
                     visual_line_to_logical)

OCR_MIN_CHARS = 20
OCR_DPI = 300
OCR_JPEG_QUALITY = 82
MAX_VECTOR_CLUSTERS_PER_PAGE = 4
# an image smaller than this is dust/decoration, not a real picture
MIN_IMAGE_PIXELS = 1024
MIN_IMAGE_SIDE = 16
MIN_IMAGE_BBOX_AREA = 9.0  # square points
# formats browsers can show directly -> keep original bytes
BROWSER_FORMATS = {"jpeg", "jpg", "png", "gif", "webp"}


# ---------------------------------------------------------------- OCR helpers

def _run_tesseract_tsv(png_path: Path, lang: str = "fas+eng") -> list[dict]:
    """Run tesseract, parse TSV word output, group into line blocks."""
    with tempfile.TemporaryDirectory() as td:
        base = str(Path(td) / "ocr")
        subprocess.run(
            ["tesseract", str(png_path), base, "--psm", "6", "-l", lang, "tsv"],
            check=True, capture_output=True, timeout=300,
        )
        tsv = (Path(base + ".tsv")).read_text(encoding="utf-8", errors="replace")
    lines: dict[tuple[int, int, int], list[dict]] = {}
    for row in tsv.splitlines()[1:]:
        cols = row.split("\t")
        if len(cols) < 12:
            continue
        if int(cols[0]) != 5:  # word level only
            continue
        try:
            block_num, par_num, line_num = int(cols[2]), int(cols[3]), int(cols[4])
            left, top, w, h = (int(float(cols[6])), int(float(cols[7])),
                               int(float(cols[8])), int(float(cols[9])))
            text = cols[11].strip()
        except ValueError:
            continue
        if not text:
            continue
        key = (block_num, par_num, line_num)
        lines.setdefault(key, []).append(
            {"left": left, "top": top, "w": w, "h": h, "text": text})
    blocks = []
    for key in sorted(lines):
        # Keep tesseract's TSV row order: word_num follows reading order
        # (right-to-left for Persian, left-to-right for English).
        words = lines[key]
        text = " ".join(wd["text"] for wd in words)
        x0 = min(wd["left"] for wd in words)
        y0 = min(wd["top"] for wd in words)
        x1 = max(wd["left"] + wd["w"] for wd in words)
        y1 = max(wd["top"] + wd["h"] for wd in words)
        blocks.append({"text": text, "bbox_px": [x0, y0, x1, y1]})
    return blocks


def _ocr_page(page: pymupdf.Page) -> list[dict]:
    pix = page.get_pixmap(dpi=OCR_DPI)
    with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tf:
        pix.save(tf.name)
        tmp = Path(tf.name)
    try:
        raw = _run_tesseract_tsv(tmp, "fas+eng")
    finally:
        tmp.unlink(missing_ok=True)
    blocks = []
    for b in raw:
        x0, y0, x1, y1 = [v * 72.0 / OCR_DPI for v in b["bbox_px"]]
        # tesseract's TSV word order is logical (reading) order for Persian
        # — only light normalization, no visual inversion.
        text = clean_text(normalize_text(b["text"]))
        if not text:
            continue
        blocks.append({
            "type": "text", "text": text,
            "bbox": [round(v, 1) for v in (x0, y0, x1, y1)],
            "lang": detect_lang(text), "ocr": True,
        })
    if blocks:
        # alignment from geometry, like text lines; font size is estimated
        # from the line height (no font info survives OCR).
        col_x0 = min(b["bbox"][0] for b in blocks)
        col_x1 = max(b["bbox"][2] for b in blocks)
        for b in blocks:
            bb = b["bbox"]
            est_size = round((bb[3] - bb[1]) / 1.2, 1)
            b["style"] = make_style(
                font_size=est_size if est_size > 0 else None,
                align=detect_align(bb[0], bb[2], col_x0, col_x1))
    return blocks


def _save_ocr_render(page: pymupdf.Page, out_dir: Path, img_counter: list[int]) -> dict | None:
    """Save the 300-DPI page render as an efficient JPEG (for scanned pages)."""
    try:
        from PIL import Image
        pix = page.get_pixmap(dpi=OCR_DPI)
        if pix.n > 3:
            pix = pymupdf.Pixmap(pymupdf.csRGB, pix)
        img = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
        img_counter[0] += 1
        name = f"img_{img_counter[0]:03d}.jpg"
        img.save(out_dir / name, "JPEG", quality=OCR_JPEG_QUALITY, optimize=True)
        return {"id": f"img_{img_counter[0]:03d}", "filename": name,
                "width": pix.width, "height": pix.height,
                "format": "jpeg", "original": False, "source": "ocr-render"}
    except Exception:
        return None


# ---------------------------------------------------------------- text / tables

def _median(values: list[float]) -> float:
    if not values:
        return 11.0
    s = sorted(values)
    n = len(s)
    return s[n // 2] if n % 2 else (s[n // 2 - 1] + s[n // 2]) / 2


def _rebuild_visual_line(chars: list[tuple[float, float, str, float]]) -> str:
    """Rebuild one line's logical text from its chars in content order.

    Sorts left-to-right (visual order), inverting RTL lines back to
    logical order. Two glyph quirks are handled:
    - Zero-width glyphs (a ligature part such as the alef in «ما», or a
      combining mark) carry a degenerate bbox at the glyph origin, which
      is NOT where the ink sits: anchor them to their partner — the next
      char for a letter (ligature), the previous char for a mark — and
      sort just before it.
    - Chars sharing one glyph bbox (ligatures, whole-word glyphs) are
      ordered by storage order: storage is read from the x trend along
      content order (logical storage: x descends; visual: x ascends), and
      ties are reversed for logical storage, kept for visual.
    """
    desc = asc = 0
    prev_x = None
    for (cx0, _cx1, _c, _s) in chars:
        if prev_x is not None:
            if cx0 < prev_x - 0.5:
                desc += 1
            elif cx0 > prev_x + 0.5:
                asc += 1
        prev_x = cx0
    logical_storage = desc >= asc

    def _key(i: int):
        x0, x1, c, _size = chars[i]
        tie = -i if logical_storage else i
        if x1 - x0 < 0.5:  # zero-width: anchor to its partner, sort before it
            if unicodedata.category(c).startswith("M"):
                if i > 0:
                    return (chars[i - 1][0], 0, tie)
            elif i + 1 < len(chars):
                return (chars[i + 1][0], 0, tie)
        return (x0, 1, tie)

    order = sorted(range(len(chars)), key=_key)
    visual = "".join(chars[i][2] for i in order)
    n_fa = len(ARABIC_LETTER.findall(visual))
    n_lat = len(re.findall(r"[A-Za-z]", visual))
    if n_fa > n_lat:
        text = visual_line_to_logical(visual)
    else:
        text = visual
    return clean_text(normalize_persian_text(text))


def _cell_text_from_chars(char_lines: list[list[dict]],
                           cell_bbox: list[float]) -> str:
    """Rebuild one table cell's text from the page's raw chars.

    For each rawdict line, take the chars whose centre falls inside the
    cell bbox and rebuild that line's fragment positionally (so a rawdict
    line spanning several cells is split correctly at the cell boundary,
    and whole-word glyphs — whose chars share one bbox — stay one line).
    """
    x0, top, x1, bottom = cell_bbox
    fragments: list[tuple[float, str]] = []
    for line_chars in char_lines:
        frag = [ch for ch in line_chars
                if x0 - 2 <= (ch["x0"] + ch["x1"]) / 2 <= x1 + 2
                and top - 2 <= (ch["y0"] + ch["y1"]) / 2 <= bottom + 2]
        if not frag:
            continue
        cy = sum((c["y0"] + c["y1"]) / 2 for c in frag) / len(frag)
        tuples = [(c["x0"], c["x1"], c["c"], c["size"]) for c in frag]
        t = _rebuild_visual_line(tuples)
        if t:
            fragments.append((cy, t))
    fragments.sort(key=lambda f: f[0])
    return "\n".join(t for _cy, t in fragments)


def _lines_of_page(page: pymupdf.Page,
                   table_bboxes: list[list[float]] | None = None
                   ) -> tuple[list[dict], float, list[list[dict]]]:
    """Rebuild lines from raw characters, ordered by position.

    PyMuPDF's span text order is unreliable for Persian (trailing periods
    land at the line start, quotes swap, numbers glue to words). Instead we
    take every character with its bbox from rawdict, sort left-to-right
    (the visual order), and invert RTL lines back to logical order.
    This works for both storage orders: naive visual-order PDFs and
    proper logical-order PDFs (InDesign/Word), because glyph positions on
    the page are always correct.

    Each line also carries its run style (size, bold, italic, color) from
    the rawdict spans, and its alignment detected from the line bbox
    against the page's text column (table lines excluded from the column).
    """
    d = page.get_text("rawdict")
    sizes: list[float] = []
    lines: list[dict] = []
    char_lines: list[list[dict]] = []
    for block in d.get("blocks", []):
        if block.get("type") != 0:
            continue
        for line in block.get("lines", []):
            # (x0, x1, char, size) in content order
            chars: list[tuple[float, float, str, float]] = []
            line_chars: list[dict] = []
            line_bold = False
            line_italic = False
            line_colors: list[int] = []
            for span in line.get("spans", []):
                size = span.get("size", 0) or 0
                flags = span.get("flags", 0) or 0
                if flags & 16:
                    line_bold = True
                if flags & 2:
                    line_italic = True
                color = span.get("color")
                if isinstance(color, int):
                    line_colors.append(color)
                for ch in span.get("chars", []):
                    c = ch.get("c", "")
                    if c:
                        chars.append((ch["bbox"][0], ch["bbox"][2], c, size))
                        line_chars.append({"x0": ch["bbox"][0], "x1": ch["bbox"][2],
                                           "y0": ch["bbox"][1], "y1": ch["bbox"][3],
                                           "c": c, "size": size})
            if not chars:
                continue
            char_lines.append(line_chars)
            sizes.append(max(c[3] for c in chars))
            text = _rebuild_visual_line(chars)
            if not text:
                continue
            x0, y0, x1, y1 = line.get("bbox", [0, 0, 0, 0])
            size = max(c[3] for c in chars)
            color = None
            if line_colors:
                # most common span color on the line
                color = rgb_int_to_hex(max(set(line_colors),
                                           key=line_colors.count))
            lines.append({"text": text, "size": size, "bold": line_bold,
                          "italic": line_italic, "color": color,
                          "bbox": [x0, y0, x1, y1]})
    # text column from lines outside tables; alignment per line vs the column
    col_lines = [ln for ln in lines
                 if not (table_bboxes and _inside_table(ln["bbox"], table_bboxes))]
    if col_lines:
        col_x0 = min(ln["bbox"][0] for ln in col_lines)
        col_x1 = max(ln["bbox"][2] for ln in col_lines)
        for ln in lines:
            ln["align"] = detect_align(ln["bbox"][0], ln["bbox"][2],
                                       col_x0, col_x1)
    else:
        for ln in lines:
            ln["align"] = "left"
    return lines, _median(sizes), char_lines


def _inside_table(bbox: list[float], table_bboxes: list[list[float]]) -> bool:
    cx = (bbox[0] + bbox[2]) / 2
    cy = (bbox[1] + bbox[3]) / 2
    for tb in table_bboxes:
        if tb[0] - 2 <= cx <= tb[2] + 2 and tb[1] - 2 <= cy <= tb[3] + 2:
            return True
    return False


def _bboxes_overlap(a: list[float], b: list[float]) -> bool:
    ox = max(0.0, min(a[2], b[2]) - max(a[0], b[0]))
    oy = max(0.0, min(a[3], b[3]) - max(a[1], b[1]))
    inter = ox * oy
    area_a = max(0.0, (a[2] - a[0]) * (a[3] - a[1]))
    area_b = max(0.0, (b[2] - b[0]) * (b[3] - b[1]))
    return inter > 0.5 * min(area_a, area_b)


def _line_style(ln: dict) -> dict:
    """The per-line style subset stored in block['lines'] entries."""
    return {"font_size": round(ln["size"], 1), "bold": bool(ln.get("bold")),
            "italic": bool(ln.get("italic")), "color": ln.get("color"),
            "align": ln.get("align", "left")}


def _group_lines(lines: list[dict], body_size: float) -> list[dict]:
    """Group sorted lines into paragraph blocks; infer headings by size.

    Each block carries a ``style`` object (font size / bold / italic /
    color / alignment / line height / spacing). When a line's style differs
    from its block's, the block also carries a ``lines`` list with the
    per-line styles, so the rendering can mirror the original line by line.
    """
    heading_sizes = sorted({ln["size"] for ln in lines if ln["size"] >= body_size * 1.3},
                           reverse=True)
    level_of = {sz: i + 1 for i, sz in enumerate(heading_sizes)}

    blocks: list[dict] = []
    lines = sorted(lines, key=lambda ln: (ln["bbox"][1], ln["bbox"][0]))
    for ln in lines:
        if ln["size"] in level_of:
            blocks.append({"type": "heading", "level": level_of[ln["size"]],
                           "text": ln["text"], "bbox": ln["bbox"],
                           "lang": detect_lang(ln["text"]),
                           "_lines": [ln]})
            continue
        if blocks and blocks[-1]["type"] == "text":
            prev = blocks[-1]
            gap = ln["bbox"][1] - prev["bbox"][3]
            if gap < max(6.0, 0.9 * ln["size"]):
                prev["text"] += "\n" + ln["text"]
                prev["bbox"] = [min(prev["bbox"][0], ln["bbox"][0]),
                                min(prev["bbox"][1], ln["bbox"][1]),
                                max(prev["bbox"][2], ln["bbox"][2]),
                                max(prev["bbox"][3], ln["bbox"][3])]
                prev["_lines"].append(ln)
                continue
        blocks.append({"type": "text", "text": ln["text"], "bbox": ln["bbox"],
                       "lang": detect_lang(ln["text"]), "_lines": [ln]})

    for b in blocks:
        blines = b.pop("_lines")
        # block style: dominant size, any bold/italic, dominant color,
        # paragraph alignment from the line alignments.
        sizes = [ln["size"] for ln in blines]
        font_size = max(set(sizes), key=sizes.count)
        colors = [ln.get("color") for ln in blines if ln.get("color")]
        color = max(set(colors), key=colors.count) if colors else None
        align = paragraph_align([ln.get("align", "left") for ln in blines])
        line_height = None
        if len(blines) > 1:
            gaps = []
            for a, c in zip(blines, blines[1:]):
                g = (c["bbox"][1] - a["bbox"][1]) / max(1.0, a["size"])
                if 0.8 <= g <= 3.0:
                    gaps.append(g)
            if gaps:
                line_height = round(_median(gaps), 2)
        b["style"] = make_style(
            font_size=font_size, bold=any(ln.get("bold") for ln in blines),
            italic=any(ln.get("italic") for ln in blines), color=color,
            align=align, line_height=line_height)
        # per-line styles: when any line varies from the block style, the
        # block carries ALL its lines with their own styles, so rendering
        # can mirror the original line by line.
        bstyle = b["style"]
        varies = any(
            _line_style(ln)["font_size"] != bstyle["font_size"]
            or _line_style(ln)["bold"] != bstyle["bold"]
            or _line_style(ln)["italic"] != bstyle["italic"]
            or _line_style(ln)["color"] != bstyle["color"]
            or _line_style(ln)["align"] != bstyle["align"]
            for ln in blines)
        if varies:
            b["lines"] = [{"text": ln["text"],
                           "bbox": [round(v, 1) for v in ln["bbox"]],
                           "style": _line_style(ln)} for ln in blines]
    return blocks


# ---------------------------------------------------------------- vector charts

def _is_chart_drawing(dr: dict) -> bool:
    """True if a drawing looks like chart graphics, not a table border.

    Table ruling lines are stroked, axis-aligned straight segments with no
    fill. Charts have filled rects, curves, or diagonal segments.
    """
    if dr.get("fill") is not None:
        return True
    for item in dr.get("items", []):
        op = item[0]
        if op in ("re", "c", "qu"):
            return True
        if op == "l":
            p1, p2 = item[1], item[2]
            if abs(p1.x - p2.x) > 0.5 and abs(p1.y - p2.y) > 0.5:
                return True  # diagonal segment
    return False


def _vector_chart_images(page: pymupdf.Page, out_dir: Path, img_counter: list[int],
                         table_bboxes: list[list[float]] | None = None) -> list[dict]:
    """Render clusters of vector drawings (charts) to PNG images.

    Groups drawings whose bboxes are close together; a cluster with many
    drawings and a decent area is rendered as an image block — unless it
    is just table ruling lines or overlaps a detected table.
    """
    try:
        drawings = page.get_drawings()
    except Exception:
        return []
    if len(drawings) < 5:
        return []
    clusters: list[list[dict]] = []
    for dr in drawings:
        r = dr["rect"]
        placed = False
        for cl in clusters:
            cx0 = min(x["rect"].x0 for x in cl)
            cy0 = min(x["rect"].y0 for x in cl)
            cx1 = max(x["rect"].x1 for x in cl)
            cy1 = max(x["rect"].y1 for x in cl)
            if r.x0 <= cx1 + 20 and r.x1 >= cx0 - 20 and r.y0 <= cy1 + 20 and r.y1 >= cy0 - 20:
                cl.append(dr)
                placed = True
                break
        if not placed:
            clusters.append([dr])
    blocks: list[dict] = []
    for cl in clusters[:MAX_VECTOR_CLUSTERS_PER_PAGE]:
        if len(cl) < 5:
            continue
        if not any(_is_chart_drawing(d) for d in cl):
            continue  # table borders / frames, not a chart
        x0 = min(d["rect"].x0 for d in cl)
        y0 = min(d["rect"].y0 for d in cl)
        x1 = max(d["rect"].x1 for d in cl)
        y1 = max(d["rect"].y1 for d in cl)
        if (x1 - x0) * (y1 - y0) < 2000:
            continue
        if table_bboxes and any(
                _bboxes_overlap([x0, y0, x1, y1], tb) for tb in table_bboxes):
            continue  # overlaps a detected table
        clip = pymupdf.Rect(x0, y0, x1, y1)
        pix = page.get_pixmap(dpi=200, clip=clip)
        img_counter[0] += 1
        name = f"img_{img_counter[0]:03d}.png"
        pix.save(out_dir / name)
        blocks.append({
            "type": "image", "image_id": f"img_{img_counter[0]:03d}",
            "bbox": [round(x0, 1), round(y0, 1), round(x1, 1), round(y1, 1)],
            "width": pix.width, "height": pix.height, "vector": True,
        })
    return blocks


# ---------------------------------------------------------------- main entry

def extract_pdf(path: Path, out_dir: Path, progress_cb=None) -> dict:
    """Extract a PDF into the v1 JSON structure. out_dir holds images/."""
    import pdfplumber

    images_dir = out_dir / "images"
    images_dir.mkdir(parents=True, exist_ok=True)
    doc = pymupdf.open(path)
    n_pages = len(doc)
    if n_pages > 500:
        raise ValueError("PDF has more than 500 pages (limit 500)")

    # --- global pass: collect every soft-mask xref so masks are never emitted
    smask_xrefs: set[int] = set()
    for pno in range(n_pages):
        for img in doc[pno].get_images(full=True):
            if img[1]:
                smask_xrefs.add(img[1])

    # --- tables per page: pdfplumber GEOMETRY only. Cell text is filled
    # from the rawdict lines in the page loop (pdfminer cell text mixes
    # logical and visual order within one table). PyMuPDF find_tables is
    # NOT used: it is ~1-4 s/page on dense books and merges columns worse.
    # Single-column "tables" (bordered text boxes) are dropped.
    tables_by_page: dict[int, list[dict]] = {}
    with pdfplumber.open(path) as pdf:
        for i, p in enumerate(pdf.pages):
            entries: list[dict] = []
            try:
                found = p.find_tables() or []
            except Exception:
                found = []
            for t in found:
                rows_geo = []
                try:
                    table_rows = t.rows or []
                except Exception:
                    table_rows = []
                for row in table_rows:
                    cells = getattr(row, "cells", None) or []
                    rows_geo.append([list(cell) for cell in cells if cell])
                ncols = max((len(r) for r in rows_geo), default=0)
                if ncols < 2:
                    continue
                entries.append({"bbox": [float(v) for v in t.bbox],
                                "rows_geo": rows_geo})
            tables_by_page[i] = entries

    images: list[dict] = []
    by_xref: dict[int, dict] = {}
    pages: list[dict] = []
    img_counter = [0]
    total_words = 0
    total_tables = 0
    skipped_masks = 0
    skipped_tiny = 0

    for pno in range(n_pages):
        page = doc[pno]
        page_no = pno + 1
        blocks: list[dict] = []

        # --- embedded raster images, original bytes, deduped by xref
        for img in page.get_images(full=True):
            xref, smask, width, height = img[0], img[1], img[2], img[3]
            if xref in smask_xrefs or xref == smask:
                skipped_masks += 1
                continue
            if width < MIN_IMAGE_SIDE or height < MIN_IMAGE_SIDE \
                    or width * height < MIN_IMAGE_PIXELS:
                skipped_tiny += 1
                continue
            rects = page.get_image_rects(xref)
            bbox = None
            if rects:
                r = rects[0]
                bbox = [round(r.x0, 1), round(r.y0, 1), round(r.x1, 1), round(r.y1, 1)]
                if (r.x1 - r.x0) * (r.y1 - r.y0) < MIN_IMAGE_BBOX_AREA:
                    skipped_tiny += 1
                    continue
            if xref in by_xref:
                rec = by_xref[xref]
                rec["pages"].append(page_no)
                blocks.append({"type": "image", "image_id": rec["id"],
                               "bbox": bbox, "width": rec["width"], "height": rec["height"]})
                continue
            try:
                info = doc.extract_image(xref)
            except Exception:
                continue
            if not info:
                continue
            ext = (info.get("ext") or "").lower()
            data: bytes = info.get("image") or b""
            if not data:
                continue
            img_counter[0] += 1
            image_id = f"img_{img_counter[0]:03d}"
            if ext in BROWSER_FORMATS:
                fname = f"{image_id}.{ext if ext != 'jpeg' else 'jpg'}"
                (images_dir / fname).write_bytes(data)
                rec = {"id": image_id, "filename": fname, "page": page_no,
                       "pages": [page_no], "width": info["width"], "height": info["height"],
                       "format": ext, "original": True, "bytes": len(data)}
            else:
                # JBIG2 / JPEG2000 etc: convert to PNG so it stays viewable.
                # Pixmaps in exotic colorspaces (DeviceN, CMYK, alpha) cannot
                # be written as PNG directly — normalize to Gray/RGB first.
                # The file is written only on success: a failed conversion
                # must not leave an empty file behind.
                fname = f"{image_id}.png"
                fpath = images_dir / fname
                try:
                    pix = pymupdf.Pixmap(doc, xref)
                    if pix.alpha:
                        pix = pymupdf.Pixmap(pix, 0)
                    if pix.n == 1:
                        if pix.colorspace != pymupdf.csGRAY:
                            pix = pymupdf.Pixmap(pymupdf.csGRAY, pix)
                    elif pix.colorspace != pymupdf.csRGB:
                        pix = pymupdf.Pixmap(pymupdf.csRGB, pix)
                    pix.save(fpath)
                    if fpath.stat().st_size == 0:
                        raise ValueError("empty PNG after conversion")
                    rec = {"id": image_id, "filename": fname, "page": page_no,
                           "pages": [page_no], "width": pix.width, "height": pix.height,
                           "format": f"png (converted from {ext})", "original": False,
                           "bytes": fpath.stat().st_size}
                except Exception:
                    fpath.unlink(missing_ok=True)
                    img_counter[0] -= 1
                    continue
            by_xref[xref] = rec
            images.append(rec)
            blocks.append({"type": "image", "image_id": image_id,
                           "bbox": bbox, "width": rec["width"], "height": rec["height"]})

        # --- vector charts (skip clusters that are table ruling lines)
        table_bboxes = [t["bbox"] for t in tables_by_page.get(pno, [])]
        for b in _vector_chart_images(page, images_dir, img_counter, table_bboxes):
            images.append({"id": b["image_id"], "filename": b["image_id"] + ".png",
                           "page": page_no, "pages": [page_no],
                           "width": b["width"], "height": b["height"],
                           "format": "png", "original": False, "source": "vector"})
            blocks.append(b)

        # --- text (or OCR when the page is effectively empty)
        lines, body_size, char_lines = _lines_of_page(page, table_bboxes)
        plain = " ".join(ln["text"] for ln in lines)
        if len(plain.strip()) < OCR_MIN_CHARS:
            ocr_blocks = _ocr_page(page)
            blocks.extend(ocr_blocks)
            total_words += sum(count_words(b["text"]) for b in ocr_blocks)
            render = _save_ocr_render(page, images_dir, img_counter)
            if render:
                render["page"] = page_no
                render["pages"] = [page_no]
                images.append(render)
                blocks.append({"type": "image", "image_id": render["id"],
                               "bbox": [0, 0, round(page.rect.width, 1),
                                        round(page.rect.height, 1)],
                               "width": render["width"], "height": render["height"],
                               "source": "ocr-render"})
        else:
            text_blocks = [ln for ln in lines if not _inside_table(ln["bbox"], table_bboxes)]
            grouped = _group_lines(text_blocks, body_size)
            blocks.extend(grouped)
            total_words += sum(count_words(b["text"]) for b in grouped if "text" in b)

        # --- tables (cell text rebuilt from the position-corrected lines)
        for t in tables_by_page.get(pno, []):
            rows: list[list[str]] = []
            for geo_row in t["rows_geo"]:
                cells = [clean_text(_cell_text_from_chars(char_lines, cb))
                         for cb in geo_row]
                if any(cells):
                    rows.append(cells)
            if not rows:
                continue
            # RTL tables read right-to-left: reverse each row to logical order
            flat = " ".join(c for r in rows for c in r)
            if len(ARABIC_LETTER.findall(flat)) > len(re.findall(r"[A-Za-z]", flat)):
                rows = [list(reversed(r)) for r in rows]
            total_tables += 1
            blocks.append({"type": "table", "rows": rows,
                           "bbox": [round(v, 1) for v in t["bbox"]]})

        # order blocks top-to-bottom, then left-to-right
        def sort_key(b: dict):
            bb = b.get("bbox") or [0, 0, 0, 0]
            return (bb[1], bb[0])
        blocks.sort(key=sort_key)
        # paragraph spacing from the gaps to the neighbouring blocks
        prev_bottom: float | None = None
        for i, b in enumerate(blocks):
            bb = b.get("bbox")
            if b.get("type") in ("text", "heading") and "style" in b and bb:
                sb = 0.0 if prev_bottom is None else max(0.0, bb[1] - prev_bottom)
                b["style"]["space_before"] = round(sb, 1)
                nxt = blocks[i + 1].get("bbox") if i + 1 < len(blocks) else None
                sa = 0.0 if not nxt else max(0.0, nxt[1] - bb[3])
                b["style"]["space_after"] = round(sa, 1)
            if bb:
                prev_bottom = bb[3] if prev_bottom is None else max(prev_bottom, bb[3])
        pages.append({"page": page_no, "blocks": blocks})
        if progress_cb:
            progress_cb(page_no, n_pages)

    doc.close()
    return {
        "filename": path.name, "filetype": "pdf", "pages": pages,
        "images": images,
        "stats": {"pages": n_pages, "words": total_words,
                  "images": len(images), "tables": total_tables,
                  "images_skipped_masks": skipped_masks,
                  "images_skipped_tiny": skipped_tiny},
    }

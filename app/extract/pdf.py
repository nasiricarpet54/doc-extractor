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
  and RTL table rows are reversed to logical (right-to-left) order. A
  "table" whose cells are (nearly) all empty is a vector chart's grid, not
  a table: it is dropped, so it cannot veto the chart render or swallow
  the chart's labels as table lines.
- DOUBLE-STRUCK TEXT: InDesign draws some headings twice at the same place
  (a bold simulation / duplicate layer). The copy is dropped at the char
  level (same glyph, same bbox, different span), so «سفری» does not become
  «سسففرریی», a lone «۰» does not become «۰\\n۰» in a table cell, and a page
  number «۲۹» does not become «۲۹۲۹».
- LABELS ON IMAGES: a short text block inside (or just outside) a picture's
  bbox is a label ON that picture (a map number, a chart axis tick, a place
  name), not a paragraph: it is marked overlay_on=<image_id> and rendered
  at its exact position on the picture, instead of as a scattered
  full-width paragraph.
- VECTOR CHARTS: clusters of vector drawings are rendered to PNG; clusters
  whose bboxes overlap are merged first, the clip is clamped to the page
  and shrunk past non-label text at its edges, so the render holds the
  chart's graphics only.
- SCANNED PAGES: a page with < 20 chars of extractable text is rendered at
  300 DPI, OCR'd (Tesseract fas+eng by default, Ketab OCR when the job
  asks for engine "ketab", BOTH when it asks for "dual", ALL THREE when
  it asks for "triple" — see app/extract/dual_ocr.py and microscopy.py)
  and the render itself is saved as an
  efficient JPEG so the page image is not lost.
  The same OCR path runs when ONE embedded image covers >= 70% of the
  page (a scanned page embedded in a born-digital PDF): its text is
  read from the image instead of the jumbled text layer, but only when
  the OCR finds substantial plausible text — a full-page photo keeps
  its text layer. A text-bearing image is never treated as just a
  picture: its text is read.
"""

from __future__ import annotations

import re
import subprocess
import tempfile
import unicodedata
from pathlib import Path

import pymupdf

from .common import (ARABIC_LETTER, clean_text, count_words, detect_align,
                     detect_lang, fix_align_for_lang, fix_align_side_only,
                     is_brand_text, is_garbage_ocr_line, is_mono_font,
                     is_logo_like_image, is_low_quality_ocr_line,
                     make_style, normalize_digits, normalize_math_operators,
                     normalize_persian_text, normalize_text,
                     ocr_plausible_fraction, paragraph_align,
                     repair_persian_zwnj, rgb_int_to_hex, to_subscript,
                     to_superscript, visual_line_to_logical)
# Dual-engine OCR helpers (reading-order sort, clean/merge, compare):
# app/extract/dual_ocr.py imports only .common, so no cycle.
from .dual_ocr import (_QUESTION_LIKE_RE, _sort_lines_reading_order,
                       _x_overlap, compare_readings,
                       compare_three_readings, merge_lines_to_blocks)

OCR_MIN_CHARS = 20
OCR_DPI = 300
OCR_JPEG_QUALITY = 82
# A page whose content is (nearly) one big image — e.g. a scanned page
# embedded in a born-digital PDF — is an IMAGE page even when it
# carries a text layer: the layer is often jumbled (wrong reading
# order) while the image holds the clean text (C405 p.50: a full-page
# "معما و سرگرمی" image, 84% of the page, whose text layer scrambles
# the knot exercise while Ketab reads it perfectly). When one embedded
# image covers at least this much of the page, the page is OCR'd and
# the OCR text replaces the text layer — but only when the OCR finds
# substantial plausible text (a full-page photo keeps its text layer).
DOMINANT_IMAGE_COVER = 0.7
IMAGE_TEXT_MIN_WORDS = 10
IMAGE_TEXT_MIN_PLAUSIBLE = 0.5
# an image smaller than this is dust/decoration, not a real picture
MIN_IMAGE_PIXELS = 1024
MIN_IMAGE_SIDE = 16
MIN_IMAGE_BBOX_AREA = 9.0  # square points
# formats browsers can show directly -> keep original bytes
BROWSER_FORMATS = {"jpeg", "jpg", "png", "gif", "webp"}

# Hard page cap per PDF. 2000 covers essentially any single textbook
# (school / university books are typically 300-900 pages) while the
# 100 MB upload cap stays the binding resource limit. Memory scales
# ~linearly and modestly with pages: the 120-page acceptance book
# produced ~8.4 KB of extracted JSON per page (~17 MB at 2000 pages),
# and the expensive work (pdfplumber tables, OCR, image handling) is
# per-page / per-10-page-chunk, not per-book — that book's measured
# peak RSS was ~541 MB on a 1 GB container, and extractions run one
# at a time (MAX_WORKERS=1 in app/main.py), so a 2000-page book stays
# inside the container. A 2000-page fully-scanned book will be slow
# (OCR per page) but must not be refused outright.
MAX_PDF_PAGES = 2000


# ---------------------------------------------------------------- OCR helpers

def _run_tesseract_tsv(png_path: Path, lang: str = "fas+eng",
                       psm: str = "6") -> list[dict]:
    """Run tesseract, parse TSV word output, group into line blocks.

    Returns lines: {"text", "bbox_px"} in tesseract's reading order
    (word_num follows reading order: right-to-left for Persian,
    left-to-right for English). A tesseract failure returns [] instead
    of raising, so one bad page never kills the whole job.
    """
    try:
        with tempfile.TemporaryDirectory() as td:
            base = str(Path(td) / "ocr")
            subprocess.run(
                ["tesseract", str(png_path), base, "--psm", psm,
                 "-l", lang, "tsv"],
                check=True, capture_output=True, timeout=300,
            )
            tsv = (Path(base + ".tsv")).read_text(encoding="utf-8",
                                                  errors="replace")
    except Exception:
        return []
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
            conf = float(cols[10])
            text = cols[11].strip()
        except ValueError:
            continue
        if not text:
            continue
        key = (block_num, par_num, line_num)
        lines.setdefault(key, []).append(
            {"left": left, "top": top, "w": w, "h": h, "text": text,
             "conf": conf})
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
        confs = [wd["conf"] for wd in words if wd["conf"] >= 0]
        blocks.append({"text": text, "bbox_px": [x0, y0, x1, y1],
                       "conf": sum(confs) / len(confs) if confs else 100.0})
    return blocks


def _preprocess_for_ocr(png_path: Path) -> Path:
    """Grayscale + autocontrast the render for tesseract.

    Scans (especially phone photos) come out low-contrast; a grayscale,
    contrast-stretched copy reads noticeably better. Returns the path of
    the processed copy (a sibling temp file the caller removes).
    """
    try:
        from PIL import Image, ImageOps
        img = Image.open(png_path).convert("L")
        img = ImageOps.autocontrast(img)
        out = png_path.with_suffix(".proc.png")
        img.save(out)
        return out
    except Exception:
        return png_path


def _group_ocr_lines(raw: list[dict], page_lang: str) -> list[dict]:
    """Group OCR lines into paragraph blocks in correct reading order.

    Tesseract emits one block per TSV line — a paragraph arrives as a
    dozen fragments. Lines are sorted top-to-bottom (within one row band,
    right-to-left for Persian, left-to-right for Latin) and merged into
    a paragraph when the vertical gap is small and the lines share the
    text column. Garbage lines (watermarks, symbol noise, short Latin
    fragments on a Persian page) are dropped.

    Implemented as clean_ocr_lines + merge_lines_to_blocks (see
    app/extract/dual_ocr.py) so the dual-engine path uses exactly the
    same cleaning and merging — behaviour unchanged.
    """
    from .dual_ocr import clean_ocr_lines, merge_lines_to_blocks
    return merge_lines_to_blocks(clean_ocr_lines(raw, page_lang))


def _dominant_image(page: pymupdf.Page) -> tuple[float, int | None, list[float] | None]:
    """The single embedded image covering the most of the page.

    Returns (cover_fraction, xref, placement_rect_in_points) — the
    rect is clipped to the page. (0.0, None, None) when the page has
    no images. A scanned page embedded in a born-digital PDF covers
    ~0.8-1.0; a photo or diagram on a text page covers far less.
    """
    try:
        pw, ph = page.rect.width, page.rect.height
        page_area = pw * ph
        if page_area <= 0:
            return 0.0, None, None
        best = 0.0
        best_xref: int | None = None
        best_rect: list[float] | None = None
        for img in page.get_images(full=True):
            for r in page.get_image_rects(img[0]):
                x0, y0 = max(r.x0, 0.0), max(r.y0, 0.0)
                x1, y1 = min(r.x1, pw), min(r.y1, ph)
                area = max(0.0, x1 - x0) * max(0.0, y1 - y0)
                if area / page_area > best:
                    best = area / page_area
                    best_xref = img[0]
                    best_rect = [x0, y0, x1, y1]
        return best, best_xref, best_rect
    except Exception:
        return 0.0, None, None


def _dominant_image_cover(page: pymupdf.Page) -> float:
    """Largest fraction of the page covered by ONE embedded image."""
    return _dominant_image(page)[0]


def _dual_blocks(ketab_raw: list[dict], tess_raw: list[dict]
                 ) -> tuple[list[dict], dict | None, str, str]:
    """Build blocks from BOTH engines' raw OCR lines (same input space).

    Returns (blocks, detail, flat, engine_used). When both engines
    produced lines, the readings are reconciled (agreement accepted,
    disagreement flagged with both readings, Ketab primary) and
    engine_used is "dual". When only one produced lines, that engine's
    lines are used and detail records the honest degradation
    (degraded=True, engines_used=[that engine]). When neither produced
    lines, blocks is [] and engine_used is "dual" (requested, both
    empty). ``flat`` is the union raw text, used for the word-count /
    plausible-fraction checks exactly like the single-engine path.
    """
    lang = detect_lang(" ".join(b["text"] for b in (ketab_raw + tess_raw)))
    if ketab_raw and tess_raw:
        consensus, detail = compare_readings(ketab_raw, tess_raw, lang)
        blocks = merge_lines_to_blocks(consensus)
        return (blocks, detail,
                " ".join(b["text"] for b in (ketab_raw + tess_raw)), "dual")
    raw = ketab_raw or tess_raw
    engine_used = ("ketab" if ketab_raw else
                   "tesseract" if tess_raw else "dual")
    detail = {"engines_used": [engine_used] if raw else [],
              "primary": engine_used, "degraded": True,
              "agreement": {"lines": 0, "agreed": 0, "disagreed": 0},
              "disagreements": []}
    blocks = _group_ocr_lines(raw, lang) if raw else []
    return blocks, detail, " ".join(b["text"] for b in raw), engine_used


def _triple_blocks(ketab_raw: list[dict], tess_raw: list[dict],
                   micro_raw: list[dict]
                   ) -> tuple[list[dict], dict | None, str, str]:
    """Build blocks from THREE engines' raw OCR lines (same input space).

    Returns (blocks, detail, flat, engine_used). When all three engines
    produced lines, the readings are reconciled with 2-of-3 voting
    (see compare_three_readings: agreement accepted, disagreement
    flagged with all three readings, Ketab primary) and engine_used
    is "triple". When an engine failed (no lines), the remaining
    engines are reconciled and the record is honest about it:
    - Microscopy missing -> the Ketab+Tesseract pair is reconciled
      with compare_readings and engine_used is "dual";
    - Ketab missing -> the two remaining engines are reconciled with
      compare_three_readings and engine_used is "dual"; primary is the
      engine that agreed most (recorded in the detail);
    - only one engine left -> its lines are used as-is.
    In every degraded case detail["degraded"] is True and
    engines_used lists exactly the engines that ran. When none
    produced lines, blocks is [] and engine_used is "triple"
    (requested, all empty). ``flat`` is the union raw text, used for
    the word-count / plausible-fraction checks exactly like the
    single-engine path.
    """
    lang = detect_lang(" ".join(b["text"] for b in
                                (ketab_raw + tess_raw + micro_raw)))
    present = [name for name, raw in
               (("ketab", ketab_raw), ("tesseract", tess_raw),
                ("microscopy", micro_raw)) if raw]
    if len(present) == 3:
        consensus, detail = compare_three_readings(
            ketab_raw, tess_raw, micro_raw, lang)
        blocks = merge_lines_to_blocks(consensus)
        return (blocks, detail,
                " ".join(b["text"] for b in
                         (ketab_raw + tess_raw + micro_raw)), "triple")
    if len(present) == 2 and set(present) == {"ketab", "tesseract"}:
        consensus, detail = compare_readings(ketab_raw, tess_raw, lang)
        detail["degraded"] = True
        blocks = merge_lines_to_blocks(consensus)
        return (blocks, detail,
                " ".join(b["text"] for b in (ketab_raw + tess_raw)), "dual")
    if len(present) == 2:
        consensus, detail = compare_three_readings(
            ketab_raw, tess_raw, micro_raw, lang)
        detail["degraded"] = True
        blocks = merge_lines_to_blocks(consensus)
        return (blocks, detail,
                " ".join(b["text"] for b in
                         (ketab_raw + tess_raw + micro_raw)), "dual")
    raw = ketab_raw or tess_raw or micro_raw
    engine_used = ("ketab" if ketab_raw else
                   "tesseract" if tess_raw else
                   "microscopy" if micro_raw else "triple")
    detail = {"engines_used": [engine_used] if raw else [],
              "primary": engine_used, "degraded": True,
              "agreement": {"lines": 0, "agreed": 0, "disagreed": 0},
              "disagreements": []}
    blocks = _group_ocr_lines(raw, lang) if raw else []
    return blocks, detail, " ".join(b["text"] for b in raw), engine_used


def _ocr_image(image_path: Path, placement: list[float],
               ocr_engine: str = "tesseract",
               label: str = "image") -> tuple[list[dict], str, int, float, str, dict | None]:
    """OCR one embedded image (a dominant image page): read the image
    itself, not the page render.

    On the page render, Ketab's layout calls the image's text figure
    text and drops it (OUT_OF_FLOW), so a dominant image page OCR'd
    from the render comes back nearly empty — the standalone
    Ketab/Tesseract runs on C405 p.50's image read it cleanly and in
    order, while the render path returned the jumbled text layer.
    Reading the image itself treats its text as body text.

    ``placement`` is the image's rect on the page in points; each OCR
    line's bbox (image pixels) is mapped into it, then expressed in
    the 300-DPI render-pixel space _group_ocr_lines expects.

    Returns (blocks, status, word_count, plausible_fraction,
    engine_used, dual_detail). dual_detail is the reconciliation record
    (see _dual_blocks / _triple_blocks) in "dual" / "triple" mode, else
    None. No render record:
    the embedded image itself is already saved as the page's picture.
    """
    proc: Path | None = None
    try:
        from PIL import Image
        from .ketab import normalize_engine, run_ketab_page_safe
        from .microscopy import run_microscopy_page_safe
        img = Image.open(image_path).convert("RGB")
        iw, ih = img.size
        if iw <= 0 or ih <= 0:
            return [], "empty", 0, 0.0, "tesseract", None
        px0, py0, px1, py1 = placement
        pw_pt, ph_pt = px1 - px0, py1 - py0
        if pw_pt <= 0 or ph_pt <= 0:
            return [], "empty", 0, 0.0, "tesseract", None
        k = OCR_DPI / 72.0

        def _map(raw: list[dict]) -> list[dict]:
            out = []
            for b in raw:
                x0, y0, x1, y1 = b["bbox_px"]
                out.append({**b, "bbox_px": [
                    (px0 + x0 / iw * pw_pt) * k,
                    (py0 + y0 / ih * ph_pt) * k,
                    (px0 + x1 / iw * pw_pt) * k,
                    (py0 + y1 / ih * ph_pt) * k,
                ]})
            return out

        engine_used = "tesseract"
        detail: dict | None = None
        eng = normalize_engine(ocr_engine)
        if eng == "triple":
            k_raw = run_ketab_page_safe(img, label)
            proc = _preprocess_for_ocr(image_path)
            t_raw = _run_tesseract_tsv(proc, "fas+eng", "6")
            m_raw = run_microscopy_page_safe(img, label)
            blocks, detail, flat, engine_used = _triple_blocks(
                _map(k_raw), _map(t_raw), _map(m_raw))
            if not blocks and count_words(flat) < 20:
                # psm 6 found almost nothing: try sparse-text segmentation
                t_raw = _run_tesseract_tsv(proc, "fas+eng", "11")
                blocks, detail, flat, engine_used = _triple_blocks(
                    _map(k_raw), _map(t_raw), _map(m_raw))
        elif eng == "dual":
            k_raw = run_ketab_page_safe(img, label)
            proc = _preprocess_for_ocr(image_path)
            t_raw = _run_tesseract_tsv(proc, "fas+eng", "6")
            blocks, detail, flat, engine_used = _dual_blocks(
                _map(k_raw), _map(t_raw))
            if not blocks and count_words(flat) < 20:
                # psm 6 found almost nothing: try sparse-text segmentation
                t_raw = _run_tesseract_tsv(proc, "fas+eng", "11")
                blocks, detail, flat, engine_used = _dual_blocks(
                    _map(k_raw), _map(t_raw))
        else:
            raw: list[dict] = []
            if eng == "ketab":
                raw = run_ketab_page_safe(img, label)
                if raw:
                    engine_used = "ketab"
            elif eng == "microscopy":
                raw = run_microscopy_page_safe(img, label)
                if raw:
                    engine_used = "microscopy"
            if not raw:
                proc = _preprocess_for_ocr(image_path)
                raw = _run_tesseract_tsv(proc, "fas+eng", "6")
            flat = " ".join(b["text"] for b in raw)
            blocks = _group_ocr_lines(_map(raw), detect_lang(flat))
            if not blocks and count_words(flat) < 20:
                # psm 6 found almost nothing: try sparse-text segmentation
                if proc is None:
                    proc = _preprocess_for_ocr(image_path)
                raw = _run_tesseract_tsv(proc, "fas+eng", "11")
                flat = " ".join(b["text"] for b in raw)
                blocks = _group_ocr_lines(_map(raw), detect_lang(flat))
        words = sum(count_words(b["text"]) for b in blocks)
        status = "ok" if blocks else "empty"
        return blocks, status, words, ocr_plausible_fraction(flat), engine_used, detail
    except Exception:
        return [], "empty", 0, 0.0, "tesseract", None
    finally:
        # _preprocess_for_ocr writes a sibling temp file; remove it
        try:
            if proc is not None and proc != image_path:
                proc.unlink(missing_ok=True)
        except Exception:
            pass


def _ocr_page(page: pymupdf.Page, out_dir: Path,
              img_counter: list[int],
              ocr_engine: str = "tesseract") -> tuple[list[dict], dict | None, str, int, float, str, dict | None]:
    """OCR one scanned page: render ONCE at 300 DPI, read it, save the
    render as an efficient JPEG from the same pixels.

    ``ocr_engine`` is "tesseract" (default), "ketab", "dual",
    "microscopy" or "triple". With "ketab" the page is read with the
    Ketab OCR book pipeline (see app/extract/ketab.py: more accurate
    Persian, ~12-22 s/page here); an empty result or any Ketab failure
    falls back to Tesseract, so a Ketab failure never ships an empty
    page. With "dual" both engines read the page and their readings
    are reconciled (see _dual_blocks: agreement accepted, disagreement
    flagged with both readings). With "triple" all three engines read
    the page and their readings are reconciled with 2-of-3 voting (see
    _triple_blocks: agreement accepted, disagreement flagged with all
    three readings, Ketab primary). With "microscopy" the page is read
    with Bina Microscopy (see app/extract/microscopy.py), falling back
    to Tesseract on empty/failure like the "ketab" branch.

    Returns (blocks, render_record, status, word_count,
    plausible_fraction, engine_used, dual_detail). dual_detail is the
    reconciliation record in "dual" / "triple" mode, else None. status is 'ok'
    when text was found, 'empty' when neither engine found anything
    (Tesseract gets a second attempt with sparse-text segmentation,
    --psm 11). plausible_fraction is the share of raw OCR tokens that
    look like real words — near 1.0 for a text page, ~0.2 when the
    engine is reading a map/diagram. A page that yields no text is
    never silently image-only: the caller adds a Persian notice block
    for it.
    """
    pix = page.get_pixmap(dpi=OCR_DPI)
    tmp: Path | None = None
    proc: Path | None = None
    render = None
    flat = ""
    engine_used = "tesseract"
    detail: dict | None = None
    try:
        from PIL import Image
        if pix.n > 3:
            pix = pymupdf.Pixmap(pymupdf.csRGB, pix)
        img = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
        img_counter[0] += 1
        name = f"img_{img_counter[0]:03d}.jpg"
        img.save(out_dir / name, "JPEG", quality=OCR_JPEG_QUALITY,
                 optimize=True)
        render = {"id": f"img_{img_counter[0]:03d}", "filename": name,
                  "width": pix.width, "height": pix.height,
                  "format": "jpeg", "original": False, "source": "ocr-render"}
        with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tf:
            pix.save(tf.name)
            tmp = Path(tf.name)
        proc = _preprocess_for_ocr(tmp)
        raw: list[dict] = []
        from .ketab import normalize_engine, run_ketab_page_safe
        from .microscopy import run_microscopy_page_safe

        eng = normalize_engine(ocr_engine)
        if eng == "triple":
            k_raw = run_ketab_page_safe(img, f"page-{page.number + 1}")
            t_raw = _run_tesseract_tsv(proc, "fas+eng", "6")
            m_raw = run_microscopy_page_safe(img, f"page-{page.number + 1}")
            blocks, detail, flat, engine_used = _triple_blocks(
                k_raw, t_raw, m_raw)
            if not blocks and count_words(flat) < 20:
                # psm 6 found almost nothing readable: try sparse-text
                # segmentation once before giving up (a real text page
                # misread at psm 6; a diagram page yields many words and
                # is not retried).
                t_raw = _run_tesseract_tsv(proc, "fas+eng", "11")
                blocks, detail, flat, engine_used = _triple_blocks(
                    k_raw, t_raw, m_raw)
        elif eng == "dual":
            k_raw = run_ketab_page_safe(img, f"page-{page.number + 1}")
            t_raw = _run_tesseract_tsv(proc, "fas+eng", "6")
            blocks, detail, flat, engine_used = _dual_blocks(k_raw, t_raw)
            if not blocks and count_words(flat) < 20:
                # psm 6 found almost nothing readable: try sparse-text
                # segmentation once before giving up (a real text page
                # misread at psm 6; a diagram page yields many words and
                # is not retried).
                t_raw = _run_tesseract_tsv(proc, "fas+eng", "11")
                blocks, detail, flat, engine_used = _dual_blocks(k_raw, t_raw)
        else:
            if eng == "ketab":
                raw = run_ketab_page_safe(img, f"page-{page.number + 1}")
                if raw:
                    engine_used = "ketab"
            elif eng == "microscopy":
                raw = run_microscopy_page_safe(img, f"page-{page.number + 1}")
                if raw:
                    engine_used = "microscopy"
            if not raw:
                raw = _run_tesseract_tsv(proc, "fas+eng", "6")
            flat = " ".join(b["text"] for b in raw)
            blocks = _group_ocr_lines(raw, detect_lang(flat))
            if not blocks and count_words(flat) < 20:
                # psm 6 found almost nothing readable: try sparse-text
                # segmentation once before giving up (a real text page
                # misread at psm 6; a diagram page yields many words and
                # is not retried).
                raw = _run_tesseract_tsv(proc, "fas+eng", "11")
                flat = " ".join(b["text"] for b in raw)
                blocks = _group_ocr_lines(raw, detect_lang(flat))
        words = sum(count_words(b["text"]) for b in blocks)
        status = "ok" if blocks else "empty"
    except Exception:
        return [], render, "empty", 0, 0.0, engine_used, None
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)
        if proc is not None and proc != tmp:
            proc.unlink(missing_ok=True)
    return blocks, render, status, words, ocr_plausible_fraction(flat), engine_used, detail


# ---------------------------------------------------------------- text / tables

def _median(values: list[float]) -> float:
    if not values:
        return 11.0
    s = sorted(values)
    n = len(s)
    return s[n // 2] if n % 2 else (s[n // 2 - 1] + s[n // 2]) / 2


def _rebuild_visual_line(chars: list[tuple[float, float, str, float, float]],
                         preserve_spaces: bool = False) -> str:
    """Rebuild one line's logical text from its chars in content order.

    Sorts left-to-right (visual order), inverting RTL lines back to
    logical order. Three glyph quirks are handled:
    - Zero-width glyphs (a ligature part such as the alef in «ما», or a
      combining mark) carry a degenerate bbox at the glyph origin, which
      is NOT where the ink sits: anchor them to their partner — the next
      char for a letter (ligature), the previous char for a mark — and
      sort just before it.
    - Chars sharing one glyph bbox (ligatures, whole-word glyphs) are
      ordered by storage order: storage is read from the x trend along
      content order (logical storage: x descends; visual: x ascends), and
      ties are reversed for logical storage, kept for visual.
    - Joiner chars (ZWNJ U+200C, ZWJ U+200D, hair space U+200A, ZWSP
      U+200B) are placed by GEOMETRY, not by content order or by x:
      in InDesign PDFs the char stream is run-scrambled, so a
      joiner's content-order neighbours are in other words entirely,
      and its bbox starts at the neighbouring letter's x0, so
      x-sorting lands it one letter too early («مغازه‌ی» ->
      «مغاز‌ه»). The joiner's x0 sits exactly at the junction — it
      equals the x1 of the glyph it follows in visual order (the
      ZWNJ at 371.7 ends the «هایی» whose ه ends at 371.7) — so the
      joiner goes right after the last visual char whose right edge
      is at (or just before) the joiner's left edge.
    - Raised/lowered chars (superscripts/subscripts, e.g. the 2 in 2²)
      are mapped to Unicode superscripts/subscripts inline.
    """
    # (x0, x1, char, size, y1); joiners are positioned by geometry.
    joiners: list[tuple[int, str, float]] = []
    body: list[tuple[float, float, str, float, float]] = []
    for i, ch in enumerate(chars):
        if ch[2] in _JOINER_CHARS:
            joiners.append((i, ch[2], ch[0]))
        else:
            body.append(ch)
    desc = asc = 0
    prev_x = None
    for (cx0, _cx1, _c, _s, _y) in body:
        if prev_x is not None:
            if cx0 < prev_x - 0.5:
                desc += 1
            elif cx0 > prev_x + 0.5:
                asc += 1
        prev_x = cx0
    logical_storage = desc >= asc

    def _key(i: int):
        x0, x1, c, _size, _y = body[i]
        tie = -i if logical_storage else i
        if x1 - x0 < 0.5:  # zero-width: anchor to its partner, sort before it
            if unicodedata.category(c).startswith("M"):
                if i > 0:
                    return (body[i - 1][0], 0, tie)
            elif i + 1 < len(body):
                return (body[i + 1][0], 0, tie)
        return (x0, 1, tie)

    order = sorted(range(len(body)), key=_key)
    # raised/lowered chars (superscripts/subscripts) map to Unicode
    # super/subscript chars inline; the baseline is the median char
    # bottom, and only smaller-size chars count (marks share the span
    # size, so diacritics are not affected).
    display: dict[int, str] = {}
    if body:
        baseline = _median([c[4] for c in body])
        med_size = _median([c[3] for c in body])
        for bi, (x0, x1, c, size, y1) in enumerate(body):
            if size < 0.9 * med_size and baseline - y1 > 0.3 * size:
                display[bi] = to_superscript(c)
            elif size < 0.9 * med_size and y1 - baseline > 0.3 * size:
                display[bi] = to_subscript(c)
            else:
                display[bi] = c
    # Place each joiner by geometry (see the docstring): right after
    # the last visual char whose right edge is at (or just before)
    # the joiner's left edge. All positions are computed against the
    # body-only sequence first, then the sequence is built in one
    # pass — inserting one by one would shift every later position
    # and push the ZWNJ into the next word.
    visual_seq: list[str] = [display[i] for i in order]
    pos_of_body = {body_i: pos for pos, body_i in enumerate(order)}
    insertions: dict[int, list[str]] = {}

    def _add_insertion(pos: int, jc: str) -> None:
        # several joiners can target one spot; keep them in content
        # order for visual storage, reversed for logical storage
        lst = insertions.setdefault(pos, [])
        if logical_storage:
            lst.insert(0, jc)
        else:
            lst.append(jc)

    for _ci, jc, jx0 in joiners:
        after = -1
        for bi, (_bx0, bx1, _bc, _bs, _by) in enumerate(body):
            if bx1 <= jx0 + 0.5:
                after = max(after, pos_of_body[bi])
        _add_insertion(after + 1, jc)
    merged: list[str] = []
    for pos in range(len(visual_seq) + 1):
        merged.extend(insertions.get(pos, []))
        if pos < len(visual_seq):
            merged.append(visual_seq[pos])
    visual = "".join(merged)
    n_fa = len(ARABIC_LETTER.findall(visual))
    n_lat = len(re.findall(r"[A-Za-z]", visual))
    if preserve_spaces:
        # A code line: RAW text. Indentation and inner spacing are
        # content (clean_text would collapse them), and no operator or
        # digit rewriting may run — '*' between numbers is code, not '×'.
        if n_fa > n_lat:
            return visual_line_to_logical(visual)
        return visual
    if n_fa > n_lat:
        text = visual_line_to_logical(visual)
    else:
        text = visual
    text = clean_text(normalize_persian_text(text))
    # digits follow the line's language — but only when the line has
    # letters to tell the language from; a digits-only line keeps its
    # digits and the block/table level decides (page language).
    if n_fa + n_lat > 0:
        lang = "fa" if n_fa >= n_lat else "en"
        text = normalize_digits(text, lang)
    text = normalize_math_operators(text)
    text = repair_persian_zwnj(text)
    return text



# joiner chars whose bbox starts at a neighbour's x0 — never x-sorted
_JOINER_CHARS = {"\u200c", "\u200d", "\u200a", "\u200b"}


_MATH_CHARS = set("0123456789۰-۹٠-٩+-*/×÷−=().,%²³⁴⁵⁶⁷⁸⁹⁰¹⁺⁻⁼⁽⁾₀₁₂₃₄₅₆₇₈₉₊₋₌₍₎")


def _is_math_like(text: str) -> bool:
    """True if a line is a math fragment (digits/operators, no letters)."""
    if not text or not text.strip():
        return False
    letters = [c for c in text if c.isalpha()]
    if letters:
        return False
    return any(c.isdigit() or c in "+-*/×÷−=()" for c in text)


def _merge_math_rows(lines: list[dict],
                     table_bboxes: list[list[float]] | None = None) -> list[dict]:
    """Merge one math expression's fragments into a single line.

    Math typesetting often emits every glyph as its own rawdict line, so
    an expression like 2² × 3 + 4 arrives as single characters stacked
    vertically. Lines in the same visual row band (baseline proximity,
    allowing superscript/subscript offsets) with small horizontal gaps
    are merged into one line; superscripts stay inline (², ³, …) and
    operators stay attached to their operands. Real paragraph gaps are
    never merged: two lines only join when their baselines are within
    half a font size and the horizontal gap is small. Lines inside a
    table are never merged (they belong to different cells).
    """
    if len(lines) < 2:
        return lines
    in_table = [bool(table_bboxes and _inside_table(ln["bbox"], table_bboxes))
                for ln in lines]
    # sort by row band, then x — math reads left-to-right
    idx = sorted(range(len(lines)),
                 key=lambda i: ((lines[i]["bbox"][1] + lines[i]["bbox"][3]) / 2,
                                lines[i]["bbox"][0]))
    used = [False] * len(lines)
    out: list[dict] = []
    for pos in range(len(idx)):
        i = idx[pos]
        if used[i] or in_table[i] or lines[i].get("mono"):
            if not used[i]:
                out.append(lines[i])
                used[i] = True
            continue
        # grow a row-band cluster starting at line i
        cluster = [i]
        used[i] = True
        cy = (lines[i]["bbox"][1] + lines[i]["bbox"][3]) / 2
        size = lines[i]["size"]
        j = pos + 1
        while j < len(idx):
            k = idx[j]
            if used[k] or in_table[k] or lines[k].get("mono"):
                j += 1
                continue
            ky = (lines[k]["bbox"][1] + lines[k]["bbox"][3]) / 2
            if abs(ky - cy) > 0.5 * max(size, lines[k]["size"]):
                break
            # horizontal gap to the nearest line already in the cluster
            kx0 = lines[k]["bbox"][0]
            gap = min(abs(kx0 - lines[m]["bbox"][2]) for m in cluster)
            gap = min(gap, min(abs(lines[k]["bbox"][2] - lines[m]["bbox"][0])
                               for m in cluster))
            if gap > 3.0 * max(size, lines[k]["size"]):
                j += 1
                continue
            cluster.append(k)
            used[k] = True
            size = max(size, lines[k]["size"])
            j += 1
        if len(cluster) > 1 and all(
                _is_math_like(lines[m]["text"]) for m in cluster):
            out.append(_join_math_cluster([lines[m] for m in cluster]))
        else:
            for m in cluster:
                out.append(lines[m])
    # keep the page's top-to-bottom order for the rest of the pipeline
    out.sort(key=lambda ln: (ln["bbox"][1], ln["bbox"][0]))
    return out


def _join_math_cluster(parts: list[dict]) -> dict:
    """Join one row-band cluster of math fragments into a single line.

    Fragments are ordered left-to-right; a raised/lowered fragment
    (superscript/subscript) attaches to its base with no space, an
    operator gets spaces around it, and digit fragments join with a
    space only when the gap is wide.
    """
    parts = sorted(parts, key=lambda ln: ln["bbox"][0])
    main = max(parts, key=lambda ln: ln["size"])
    baseline = main["bbox"][3]
    main_size = main["size"]
    text_parts: list[str] = []
    prev = None
    for ln in parts:
        t = ln["text"].strip()
        if not t:
            continue
        # raised / lowered fragment -> superscript / subscript, no space
        if ln is not main and ln["size"] < 0.9 * main_size:
            if baseline - ln["bbox"][3] > 0.25 * main_size:
                t = to_superscript(t)
            elif ln["bbox"][3] - baseline > 0.25 * main_size:
                t = to_subscript(t)
        if prev is not None:
            gap = ln["bbox"][0] - prev["bbox"][2]
            is_op = t in {"*", "+", "-", "×", "÷", "−", "=", "/"} or \
                prev["text"].strip() in {"*", "+", "-", "×", "÷", "−", "=", "/"}
            raised = ln["text"].strip() != t  # superscript/subscript mapped
            if is_op or raised:
                text_parts.append(" ")
            elif gap > 0.6 * main_size:
                text_parts.append(" ")
        text_parts.append(t)
        prev = ln
    x0 = min(ln["bbox"][0] for ln in parts)
    y0 = min(ln["bbox"][1] for ln in parts)
    x1 = max(ln["bbox"][2] for ln in parts)
    y1 = max(ln["bbox"][3] for ln in parts)
    return {"text": "".join(text_parts), "size": main_size,
            "bold": any(ln.get("bold") for ln in parts),
            "italic": any(ln.get("italic") for ln in parts),
            "color": main.get("color"),
            "bbox": [x0, y0, x1, y1]}


def _merge_fractions(lines: list[dict],
                     table_bboxes: list[list[float]] | None = None) -> list[dict]:
    """Merge a stacked fraction (numerator over denominator) into 'a/b'.

    Two short math-like lines, one above the other, vertically aligned
    (x-centres close) with a baseline gap of ~0.7–1.6 font sizes, are a
    fraction, not two expressions. The result keeps '/' (a fraction, not
    a division), so the operator normalizer leaves it alone.
    """
    if len(lines) < 2:
        return lines
    in_table = [bool(table_bboxes and _inside_table(ln["bbox"], table_bboxes))
                for ln in lines]
    order = sorted(range(len(lines)), key=lambda i: (lines[i]["bbox"][1],
                                                     lines[i]["bbox"][0]))
    used = [False] * len(lines)
    out: list[dict] = []
    for pos, i in enumerate(order):
        if used[i]:
            continue
        used[i] = True
        merged = lines[i]
        if not in_table[i] and not lines[i].get("mono") and \
                _is_math_like(lines[i]["text"]):
            for j in order[pos + 1:]:
                if used[j] or in_table[j] or lines[j].get("mono"):
                    continue
                a, b = lines[i], lines[j]
                ax = (a["bbox"][0] + a["bbox"][2]) / 2
                bx = (b["bbox"][0] + b["bbox"][2]) / 2
                gap = b["bbox"][1] - a["bbox"][3]
                size = max(a["size"], b["size"])
                if (abs(ax - bx) <= 0.5 * size and 0.2 * size <= gap <= 1.6 * size
                        and _is_math_like(b["text"])
                        and len(a["text"].strip()) <= 4
                        and len(b["text"].strip()) <= 4):
                    merged = {
                        "text": f"{a['text'].strip()}/{b['text'].strip()}",
                        "size": size,
                        "bold": a.get("bold") or b.get("bold"),
                        "italic": a.get("italic") or b.get("italic"),
                        "color": a.get("color"),
                        "bbox": [min(a["bbox"][0], b["bbox"][0]),
                                 a["bbox"][1],
                                 max(a["bbox"][2], b["bbox"][2]),
                                 b["bbox"][3]],
                    }
                    used[j] = True
                    break
        out.append(merged)
    out.sort(key=lambda ln: (ln["bbox"][1], ln["bbox"][0]))
    return out


def _bboxes_overlap_substantially(a: list[float], b: list[float],
                                  x_frac: float = 0.4,
                                  y_frac: float = 0.5) -> bool:
    """True if a and b overlap by at least x_frac of the narrower width
    and y_frac of the narrower height. Two copies of a double-drawn
    text layer overlap that much (the page number '63' drawn twice,
    offset by ~one glyph width, still overlaps ~48% in x, ~93% in y);
    two distinct lines never do — they sit a full line height apart.
    """
    ox = min(a[2], b[2]) - max(a[0], b[0])
    oy = min(a[3], b[3]) - max(a[1], b[1])
    if ox <= 0 or oy <= 0:
        return False
    w = min(a[2] - a[0], b[2] - b[0])
    h = min(a[3] - a[1], b[3] - b[1])
    return ox >= x_frac * w and oy >= y_frac * h


def _dedupe_duplicate_spans(spans: list[dict]) -> list[dict]:
    """Drop the earlier copy of a span whose text is drawn twice at
    (nearly) the same place. InDesign draws some text — page numbers,
    headings — twice, the second copy offset by up to a glyph width
    (same line, two spans, both '63'); only the later copy is visible
    in the render (verified by ink measurement), so the later copy is
    kept and its bbox is the one that matches what the reader sees.
    """
    out: list[dict] = []
    for sp in spans:
        text = "".join(ch.get("c", "") for ch in sp.get("chars", []))
        dup_idx = None
        for i, prev in enumerate(out):
            ptext = "".join(ch.get("c", "") for ch in prev.get("chars", []))
            if (ptext == text and text
                    and _bboxes_overlap_substantially(
                        prev.get("bbox") or [0, 0, 0, 0],
                        sp.get("bbox") or [0, 0, 0, 0])):
                dup_idx = i
                break
        if dup_idx is not None:
            out[dup_idx] = sp
        else:
            out.append(sp)
    return out


def _dedupe_double_struck(raw: list[dict]) -> list[dict]:
    """Drop double-struck chars: the same glyph drawn twice at the same
    place (an InDesign bold-simulation / duplicate text layer). Without
    this, a heading rebuilds with every letter doubled («سفری به تخت
    جمشید» -> «سسففرریی ببهه تتخختت ججمششیید»), a lone «۰» becomes
    «۰\\n۰» in a table cell, and a page number «۲۹» becomes «۲۹۲۹».

    Only chars from DIFFERENT spans are deduped: chars sharing one
    glyph bbox inside a single span (ligatures, whole-word glyphs such
    as «ماما») are legitimate repeats and are kept.
    """
    if len(raw) < 2:
        return raw
    keep: list[dict] = []
    for ch in raw:
        dup = False
        for k in keep:
            if (k["c"] == ch["c"] and k["span"] != ch["span"]
                    and abs(k["size"] - ch["size"]) <= 0.5
                    and abs(k["x0"] - ch["x0"]) <= 0.75
                    and abs(k["x1"] - ch["x1"]) <= 0.75
                    and abs(k["y0"] - ch["y0"]) <= 0.75
                    and abs(k["y1"] - ch["y1"]) <= 0.75):
                dup = True
                break
        if not dup:
            keep.append(ch)
    return keep


def _dedupe_duplicate_lines(lines: list[dict]) -> list[dict]:
    """Drop a line that repeats an earlier line's text at (nearly) the
    same position — a duplicate text layer, not content. The two strikes
    of a page number can sit a few pt apart (one line at y 712.2, its
    copy at y 710.8, offset ~4pt in x), so the test is bbox overlap,
    not centre distance; a real second line is a full line height away
    and never overlaps. The later copy is kept: it is the one visible
    in the render (verified by ink measurement). Different positions
    (a repeated heading, a table row) are kept."""
    out: list[dict] = []
    for ln in lines:
        dup_idx = None
        for i, prev in enumerate(out):
            if (prev["text"] == ln["text"]
                    and _bboxes_overlap_substantially(
                        prev["bbox"], ln["bbox"])):
                dup_idx = i
                break
        if dup_idx is not None:
            out[dup_idx] = ln
        else:
            out.append(ln)
    return out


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
        tuples = [(c["x0"], c["x1"], c["c"], c["size"], c["y1"]) for c in frag]
        t = _rebuild_visual_line(tuples)
        if t:
            fragments.append((cy, t))
    fragments.sort(key=lambda f: f[0])
    # a duplicate text layer rebuilds the same fragment twice at the
    # same height («نخستین شهرها…» / «نخستین شهرها…»): keep one copy
    deduped: list[tuple[float, str]] = []
    for cy, t in fragments:
        if any(t == dt and abs(cy - dcy) < 3.0 for dcy, dt in deduped):
            continue
        deduped.append((cy, t))
    return "\n".join(t for _cy, t in deduped)


def _split_line_by_gap(chars, line_chars, threshold: float
                       ) -> list[tuple[list, list]]:
    """Split one rawdict line at a wide empty horizontal gap.

    PyMuPDF merges two columns that share a row into a single line
    before _lines_of_page sees it, so the two columns end up as one
    block with no space between them. Sort the chars by x and split
    where the empty gap between two neighbours exceeds the threshold
    (a column gutter; a justified line's word gaps are ~3pt, so a
    12pt+ gap is not a word space). Each group keeps its chars in
    content order, so _rebuild_visual_line still sees the right
    storage order for ZWNJ placement.
    """
    if len(chars) < 2:
        return [(chars, line_chars)]
    order = sorted(range(len(chars)), key=lambda i: chars[i][0])
    groups_idx: list[list[int]] = [[order[0]]]
    for prev, cur in zip(order, order[1:]):
        if chars[cur][0] - chars[prev][1] > threshold:
            groups_idx.append([cur])
        else:
            groups_idx[-1].append(cur)
    if len(groups_idx) == 1:
        return [(chars, line_chars)]
    out = []
    for g in groups_idx:
        keep = set(g)
        out.append(([chars[i] for i in range(len(chars)) if i in keep],
                    [line_chars[i] for i in range(len(line_chars))
                     if i in keep]))
    return out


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
    Math fragments in one visual row band are merged into a single line
    (see _merge_math_rows), and stacked fractions into 'a/b'.
    Scanner-branding lines (CamScanner etc.) are dropped here.
    """
    d = page.get_text("rawdict")
    sizes: list[float] = []
    lines: list[dict] = []
    char_lines: list[list[dict]] = []
    for block in d.get("blocks", []):
        if block.get("type") != 0:
            continue
        for line in block.get("lines", []):
            # (x0, x1, char, size, y1) in content order
            raw_chars: list[dict] = []
            line_bold = False
            line_italic = False
            line_colors: list[int] = []
            for si, span in enumerate(
                    _dedupe_duplicate_spans(line.get("spans", []))):
                size = span.get("size", 0) or 0
                flags = span.get("flags", 0) or 0
                if flags & 16:
                    line_bold = True
                if flags & 2:
                    line_italic = True
                color = span.get("color")
                if isinstance(color, int):
                    line_colors.append(color)
                span_mono = is_mono_font(span.get("font"))
                for ch in span.get("chars", []):
                    c = ch.get("c", "")
                    if c:
                        raw_chars.append({"x0": ch["bbox"][0], "x1": ch["bbox"][2],
                                          "y0": ch["bbox"][1], "y1": ch["bbox"][3],
                                          "c": c, "size": size, "span": si,
                                          "mono": span_mono})
            # double-struck text (the same glyph drawn twice at the same
            # place) would rebuild as doubled letters — drop the copy
            raw_chars = _dedupe_double_struck(raw_chars)
            # A line is code when (nearly) all its letters come from a
            # monospace font — a whole listing line, not an inline
            # snippet inside a paragraph line.
            _mono_n = sum(1 for rc in raw_chars
                          if rc.get("mono") and rc["c"].strip())
            _tot_n = sum(1 for rc in raw_chars if rc["c"].strip())
            line_mono = _tot_n > 0 and _mono_n >= 0.7 * _tot_n
            chars = [(rc["x0"], rc["x1"], rc["c"], rc["size"], rc["y1"])
                     for rc in raw_chars]
            line_chars = [{"x0": rc["x0"], "x1": rc["x1"], "y0": rc["y0"],
                           "y1": rc["y1"], "c": rc["c"], "size": rc["size"]}
                          for rc in raw_chars]
            if not chars:
                continue
            # PyMuPDF merges two columns on one row into a single line:
            # split at a wide empty horizontal gap before rebuilding.
            size = max(c[3] for c in chars)
            groups = _split_line_by_gap(chars, line_chars, max(12.0, size))
            _lx0, y0, _lx1, y1 = line.get("bbox", [0, 0, 0, 0])
            color = None
            if line_colors:
                # most common span color on the line
                color = rgb_int_to_hex(max(set(line_colors),
                                           key=line_colors.count))
            for gchars, gline_chars in groups:
                char_lines.append(gline_chars)
                sizes.append(max(c[3] for c in gchars))
                text = _rebuild_visual_line(gchars,
                                            preserve_spaces=line_mono)
                if not text:
                    continue
                if is_brand_text(text):
                    continue  # scanner-app branding / watermark, not content
                gx0 = min(c[0] for c in gchars)
                gx1 = max(c[1] for c in gchars)
                gsize = max(c[3] for c in gchars)
                lines.append({"text": text, "size": gsize, "bold": line_bold,
                              "italic": line_italic, "color": color,
                              "mono": line_mono,
                              "bbox": [gx0, y0, gx1, y1]})
    lines = _dedupe_duplicate_lines(lines)
    lines = _merge_math_rows(lines, table_bboxes)
    lines = _merge_fractions(lines, table_bboxes)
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


# _sort_lines_reading_order and _x_overlap moved to
# app/extract/dual_ocr.py (imported at the top of this file); they are
# re-exported from here so existing users keep working.


def _group_lines(lines: list[dict], body_size: float,
                 default_lang: str = "fa") -> list[dict]:
    """Group sorted lines into paragraph blocks; infer headings by size.

    Each block carries a ``style`` object (font size / bold / italic /
    color / alignment / line height / spacing). When a line's style differs
    from its block's, the block also carries a ``lines`` list with the
    per-line styles, so the rendering can mirror the original line by line.
    A line only joins the previous paragraph when it sits in the same
    text column (x-overlap), so a sidebar or margin note never merges
    into the body text. Alignment follows the block's language: Persian
    paragraphs are justified (multi-line) or right, Latin paragraphs
    justified or left — never the other side. Blocks with no letters at
    all (a lone page number) follow the page's language (default_lang).
    """
    heading_sizes = sorted({ln["size"] for ln in lines if ln["size"] >= body_size * 1.3},
                           reverse=True)
    level_of = {sz: i + 1 for i, sz in enumerate(heading_sizes)}

    blocks: list[dict] = []
    lines = _sort_lines_reading_order(lines)
    for ln in lines:
        if ln.get("mono"):
            # A code listing: consecutive monospace lines merge into ONE
            # code block — never a heading, never merged into a
            # paragraph. A gap wider than ~1.6 line heights is a blank
            # line inside the listing (the PDF has no glyph for it);
            # a wider gap starts a new block.
            if blocks and blocks[-1]["type"] == "code":
                prev = blocks[-1]
                gap = ln["bbox"][1] - prev["bbox"][3]
                if gap < 2.2 * ln["size"]:
                    if gap > 1.6 * ln["size"]:
                        prev["_lines"].append({**ln, "text": ""})
                    prev["_lines"].append(ln)
                    prev["bbox"] = [min(prev["bbox"][0], ln["bbox"][0]),
                                    min(prev["bbox"][1], ln["bbox"][1]),
                                    max(prev["bbox"][2], ln["bbox"][2]),
                                    max(prev["bbox"][3], ln["bbox"][3])]
                    continue
            blocks.append({"type": "code", "text": ln["text"],
                           "bbox": ln["bbox"], "lang": "en", "_lines": [ln]})
            continue
        if ln["size"] in level_of:
            blocks.append({"type": "heading", "level": level_of[ln["size"]],
                           "text": ln["text"], "bbox": ln["bbox"],
                           "lang": detect_lang(ln["text"]),
                           "_lines": [ln]})
            continue
        if blocks and blocks[-1]["type"] == "text":
            prev = blocks[-1]
            gap = ln["bbox"][1] - prev["bbox"][3]
            if gap < max(6.0, 0.9 * ln["size"]) and \
                    _x_overlap(ln["bbox"], prev["bbox"]) >= 0.4:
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
        if b["type"] == "code":
            # Indentation is geometry here: the PDF stores no leading
            # space glyphs, so rebuild it from each line's x0 relative
            # to the block's left edge (a monospace advance is
            # ~0.6 × the font size).
            min_x0 = min(ln["bbox"][0] for ln in blines)
            med_size = _median([ln["size"] for ln in blines]) or 10.0
            space_w = max(1.0, 0.6 * med_size)
            out_lines = []
            for ln in blines:
                indent = int(round((ln["bbox"][0] - min_x0) / space_w))
                out_lines.append(" " * max(0, indent) + ln["text"])
            while out_lines and not out_lines[-1].strip():
                out_lines.pop()
            b["text"] = "\n".join(out_lines)
            b["lang"] = "en"
            continue
        # block language: from its letters, or the page's language when
        # the block has none (a lone number, a formula).
        b_text = "\n".join(ln["text"] for ln in blines)
        if ARABIC_LETTER.search(b_text) or re.search(r"[A-Za-z]", b_text):
            lang = detect_lang(b_text)
        else:
            lang = default_lang
        b["lang"] = lang
        for ln in blines:
            # digits-only lines have no language of their own: they follow
            # the block's language (a Persian paragraph's '1402' is ۱۴۰۲).
            # Lines with letters were already normalized per-line.
            if not ARABIC_LETTER.search(ln["text"]) and \
                    not re.search(r"[A-Za-z]", ln["text"]):
                ln["text"] = normalize_digits(ln["text"], lang)
        b["text"] = "\n".join(ln["text"] for ln in blines)
        # block style: dominant size, any bold/italic, dominant color,
        # paragraph alignment from the line alignments, then the
        # language-dependent alignment rule.
        sizes = [ln["size"] for ln in blines]
        font_size = max(set(sizes), key=sizes.count)
        colors = [ln.get("color") for ln in blines if ln.get("color")]
        color = max(set(colors), key=colors.count) if colors else None
        align = paragraph_align([ln.get("align", "left") for ln in blines])
        align = fix_align_for_lang(align, lang, len(blines) > 1)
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
        # can mirror the original line by line. Per-line alignment gets
        # the side-only language override (never left for Persian, never
        # right for Latin).
        bstyle = b["style"]
        for ln in blines:
            ln["align"] = fix_align_side_only(ln.get("align", "left"), lang)
        varies = any(
            _line_style(ln)["font_size"] != bstyle["font_size"]
            or _line_style(ln)["bold"] != bstyle["bold"]
            or _line_style(ln)["italic"] != bstyle["italic"]
            or _line_style(ln)["color"] != bstyle["color"]
            or _line_style(ln)["align"] != bstyle["align"]
            for ln in blines)
        # Hidden-key geometry: exam-like blocks (numbered stem /
        # option marker) keep per-line bboxes+styles even when the
        # style is uniform, so each option can be located later.
        if varies or any(_QUESTION_LIKE_RE.search(ln["text"])
                         for ln in blines):
            b["lines"] = [{"text": ln["text"],
                           "bbox": [round(v, 1) for v in ln["bbox"]],
                           "style": _line_style(ln)} for ln in blines]
    return blocks


# ---------------------------------------------------------------- vector charts

MAX_VECTOR_CLUSTERS_PER_PAGE = 8


def _drawing_clusters(page: pymupdf.Page) -> list[list[dict]]:
    """Group a page's vector drawings into clusters (single pass, then
    merge clusters whose bboxes overlap — a single-pass grouping can
    split one chart when a bar is drawn before the cluster grew to
    cover it)."""
    try:
        drawings = page.get_drawings()
    except Exception:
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

    def _bbox(cl: list[dict]) -> list[float]:
        return [min(d["rect"].x0 for d in cl), min(d["rect"].y0 for d in cl),
                max(d["rect"].x1 for d in cl), max(d["rect"].y1 for d in cl)]

    def _touches(a: list[dict], b: list[dict], gap: float = 2.0) -> bool:
        ax0, ay0, ax1, ay1 = _bbox(a)
        bx0, by0, bx1, by1 = _bbox(b)
        return (ax0 <= bx1 + gap and ax1 >= bx0 - gap
                and ay0 <= by1 + gap and ay1 >= by0 - gap)

    changed = True
    while changed:
        changed = False
        for i in range(len(clusters)):
            for j in range(i + 1, len(clusters)):
                if _touches(clusters[i], clusters[j]):
                    clusters[i].extend(clusters[j])
                    del clusters[j]
                    changed = True
                    break
            if changed:
                break
    return clusters


def _shrink_clip_for_text(clip: list[float],
                          text_blocks: list[dict] | None) -> list[float]:
    """Shrink a chart clip so it does not bake in non-label text that
    overlaps the clip's edges (e.g. the paragraph starting right below
    a chart — its first line would otherwise appear half-cut at the
    image's bottom edge, and again as flow text below it).

    Only edge-adjacent text (starting within 25pt of the edge) shrinks
    an edge, and never by more than 25pt, so the chart's own graphics
    are never cut away. Label blocks are not shrunk past: they are drawn
    over the image as overlays instead (see _attach_image_labels). A
    block is used (not a bare line) so a short first line of a paragraph
    is recognised as paragraph text, not as a label.
    """
    if not text_blocks:
        return clip
    x0, y0, x1, y1 = clip
    for b in text_blocks:
        if _is_label_block(b):
            continue
        bb = b.get("bbox") or [0, 0, 0, 0]
        lx0, ly0, lx1, ly1 = bb
        if lx1 <= x0 or lx0 >= x1 or ly1 <= y0 or ly0 >= y1:
            continue  # does not overlap the clip at all
        if y1 - 25 < ly0 < y1:
            y1 = min(y1, ly0 - 2)
        if y0 < ly1 < y0 + 25:
            y0 = max(y0, ly1 + 2)
        if x1 - 25 < lx0 < x1:
            x1 = min(x1, lx0 - 2)
        if x0 < lx1 < x0 + 25:
            x0 = max(x0, lx1 + 2)
    if x1 - x0 < 50 or y1 - y0 < 50:
        return clip
    return [x0, y0, x1, y1]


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
                         table_bboxes: list[list[float]] | None = None,
                         text_blocks: list[dict] | None = None) -> list[dict]:
    """Render clusters of vector drawings (charts) to PNG images.

    Groups drawings whose bboxes are close together; a cluster with many
    drawings and a decent area is rendered as an image block — unless it
    is just table ruling lines or overlaps a detected table. The clip is
    clamped to the page (a drawing may extend far off-page) and shrunk
    past non-label text at its edges, so the render holds the chart's
    graphics only; the chart's labels are drawn over it as overlays.
    """
    clusters = _drawing_clusters(page)
    if sum(len(cl) for cl in clusters) < 5:
        return []
    pw, ph = page.rect.width, page.rect.height
    blocks: list[dict] = []
    for cl in clusters[:MAX_VECTOR_CLUSTERS_PER_PAGE]:
        if len(cl) < 5:
            continue
        if not any(_is_chart_drawing(d) for d in cl):
            continue  # table borders / frames, not a chart
        x0 = max(0.0, min(d["rect"].x0 for d in cl))
        y0 = max(0.0, min(d["rect"].y0 for d in cl))
        x1 = min(pw, max(d["rect"].x1 for d in cl))
        y1 = min(ph, max(d["rect"].y1 for d in cl))
        if (x1 - x0) * (y1 - y0) < 2000:
            continue
        if table_bboxes and any(
                _bboxes_overlap([x0, y0, x1, y1], tb) for tb in table_bboxes):
            continue  # overlaps a detected table
        x0, y0, x1, y1 = _shrink_clip_for_text([x0, y0, x1, y1], text_blocks)
        if (x1 - x0) * (y1 - y0) < 2000:
            continue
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


# ---------------------------------------------------------------- image labels

_LABEL_MAX_CHARS = 30
_LABEL_MAX_WIDTH = 150.0
_LABEL_MAX_LINES = 2
# an image smaller than this is a decoration / icon, not a labelled figure
_MIN_OVERLAY_IMAGE_AREA = 5000.0


def _is_label_block(b: dict) -> bool:
    """True for a short text block that annotates a picture — an axis
    tick, a map name, a numbered marker — as opposed to a paragraph."""
    if b.get("type") not in ("text", "heading"):
        return False
    text = b.get("text", "")
    if not text or len(text) > _LABEL_MAX_CHARS:
        return False
    if text.count("\n") + 1 > _LABEL_MAX_LINES:
        return False
    bb = b.get("bbox") or [0, 0, 0, 0]
    return (bb[2] - bb[0]) <= _LABEL_MAX_WIDTH


def _attach_image_labels(blocks: list[dict]) -> int:
    """Attach label-like text blocks to the image they annotate.

    A short text block fully inside an image's bbox (expanded by a
    small margin, so axis labels just outside a chart count too) is a
    label ON that image, not a paragraph: mark it overlay_on=<image_id>
    so renderers can draw it at its exact position on the picture
    instead of as a scattered full-width paragraph with huge gaps.
    Identical labels at the same position (a duplicate text layer) are
    dropped outright. Returns the number of labels attached.
    """
    images = [b for b in blocks if b.get("type") == "image"
              and b.get("source") != "ocr-render"]
    attached = 0
    seen: list[tuple[str, list[float]]] = []
    for im in images:
        ib = im.get("bbox") or [0, 0, 0, 0]
        w, h = ib[2] - ib[0], ib[3] - ib[1]
        if w * h < _MIN_OVERLAY_IMAGE_AREA:
            continue
        margin = min(45.0, 0.15 * max(w, h))
        ex = [ib[0] - margin, ib[1] - margin, ib[2] + margin, ib[3] + margin]
        for b in blocks:
            if b.get("overlay_on") or not _is_label_block(b):
                continue
            bb = b.get("bbox") or [0, 0, 0, 0]
            if bb[0] >= ex[0] and bb[1] >= ex[1] and bb[2] <= ex[2] and bb[3] <= ex[3]:
                dup = any(b.get("text") == t
                          and abs(bb[0] - sb[0]) <= 2 and abs(bb[1] - sb[1]) <= 2
                          and abs(bb[2] - sb[2]) <= 2 and abs(bb[3] - sb[3]) <= 2
                          for t, sb in seen)
                if dup:
                    b["__drop__"] = True
                    continue
                b["overlay_on"] = im.get("image_id")
                seen.append((b.get("text"), bb))
                attached += 1
    blocks[:] = [b for b in blocks if not b.get("__drop__")]
    return attached


# ---------------------------------------------------------------- main entry

TABLE_CHUNK_PAGES = 10  # pdfplumber pages per open (see below)


def _tables_for_chunk(path: Path, start: int, count: int) -> dict[int, list[dict]]:
    """pdfplumber table GEOMETRY for a chunk of pages (0-based).

    pdfplumber/pdfminer keeps every visited page's layout in memory:
    running find_tables over all 120 pages in one open grows RSS by
    ~240 MB and never gives it back — enough, with the rest of the
    pipeline, to OOM a 1 GB container. Opening a fresh pdfplumber for
    each 10-page chunk bounds that to ~30 MB with no slowdown.
    Cell text is NOT taken from pdfplumber (its order mixes logical and
    visual order within one table); only the geometry is used, and cell
    text is rebuilt from the position-corrected rawdict lines.
    PyMuPDF find_tables is NOT used: it is ~1-4 s/page on dense books
    and merges columns worse. Single-column "tables" (bordered text
    boxes) are dropped.
    """
    import pdfplumber

    out: dict[int, list[dict]] = {}
    with pdfplumber.open(path) as pdf:
        for i in range(start, min(start + count, len(pdf.pages))):
            p = pdf.pages[i]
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
            out[i] = entries
    return out


def _sort_blocks_reading_order(blocks: list[dict]) -> list[dict]:
    """Order a page's blocks as they are read: top to bottom; within one
    visual row band, right-to-left for RTL-dominant pages and
    left-to-right for Latin pages (so a right-column block comes before
    a left-column block on a Persian page, not after it)."""
    if not blocks:
        return blocks
    fa = sum(len(ARABIC_LETTER.findall(b.get("text", "")))
             for b in blocks if "text" in b)
    lat = sum(len(re.findall(r"[A-Za-z]", b.get("text", "")))
              for b in blocks if "text" in b)
    rtl = fa >= lat
    band_h = 24.0

    def key(b: dict):
        bb = b.get("bbox") or [0, 0, 0, 0]
        band = int(bb[1] // band_h)
        x = -bb[0] if rtl else bb[0]
        return (band, x, bb[1])

    return sorted(blocks, key=key)


def _drop_repeated_margin_lines(result: dict) -> int:
    """Drop watermark / running-header lines that repeat identically in
    the page margin on many pages (e.g. a scanner's «CamScanner» footer
    or a site watermark). Only short, non-numeric lines in the top or
    bottom margin band (70 pt) that repeat on 4+ pages are dropped, so
    real content — worksheet labels, table month names, page numbers —
    is untouched.
    """
    from collections import Counter
    occurrences: dict[str, list[tuple[int, dict, int]]] = {}
    for page in result["pages"]:
        # page height from the blocks themselves (A4 ~842 pt by default)
        height = 842.0
        for b in page["blocks"]:
            bb = b.get("bbox") or [0, 0, 0, 0]
            height = max(height, bb[3])
        for b in page["blocks"]:
            if b.get("type") not in ("text", "heading"):
                continue
            bb = b.get("bbox") or [0, 0, 0, 0]
            in_margin = bb[1] < 70 or bb[3] > height - 70
            if not in_margin:
                continue
            for li, line in enumerate(b.get("text", "").split("\n")):
                s = line.strip()
                if 2 <= len(s) <= 40 and not s.isdigit() \
                        and not re.fullmatch(r"[0-9۰-۹.,،]+", s):
                    occurrences.setdefault(s, []).append(
                        (page["page"], b, li))
    dropped = 0
    for s, occ in occurrences.items():
        pages = {p for p, _b, _li in occ}
        if len(pages) < 4:
            continue
        for _pno, b, _li in occ:
            lines = b["text"].split("\n")
            if s in [ln.strip() for ln in lines]:
                lines = [ln for ln in lines if ln.strip() != s]
                b["text"] = "\n".join(lines)
                dropped += 1
                if "lines" in b:
                    b["lines"] = [ln for ln in b["lines"]
                                  if ln["text"].strip() != s]
        # drop blocks emptied by the filter
        for page in result["pages"]:
            page["blocks"] = [b for b in page["blocks"]
                              if not (b.get("type") in ("text", "heading")
                                      and not b.get("text", "").strip())]
    return dropped


def extract_pdf(path: Path, out_dir: Path, progress_cb=None,
                ocr_engine: str = "tesseract") -> dict:
    """Extract a PDF into the v1 JSON structure. out_dir holds images/.

    ``ocr_engine`` is "tesseract" (default), "ketab", "dual",
    "microscopy" or "triple" — it only affects scanned pages (see
    _ocr_page); born-digital pages never touch OCR. With "dual" both
    engines read each OCR-needed page and their readings are reconciled
    (agreement accepted, disagreement flagged with both readings kept;
    see app/extract/dual_ocr.py and QUEUE-extraction-pipeline.md).
    With "triple" all three engines read each OCR-needed page and
    their readings are reconciled with 2-of-3 voting (Ketab primary;
    see compare_three_readings).
    """
    images_dir = out_dir / "images"
    images_dir.mkdir(parents=True, exist_ok=True)
    doc = pymupdf.open(path)
    n_pages = len(doc)
    if n_pages > MAX_PDF_PAGES:
        raise ValueError(
            f"PDF has more than {MAX_PDF_PAGES} pages "
            f"(limit {MAX_PDF_PAGES})")

    # --- global pass: collect every soft-mask xref so masks are never emitted
    smask_xrefs: set[int] = set()
    for pno in range(n_pages):
        for img in doc[pno].get_images(full=True):
            if img[1]:
                smask_xrefs.add(img[1])

    # --- tables are computed per 10-page chunk inside the page loop
    # (see _tables_for_chunk): one pdfplumber open over the whole book
    # grows RSS by ~240 MB and OOMs a 1 GB container.
    tables_by_page: dict[int, list[dict]] = {}
    tables_chunk_start = -1

    images: list[dict] = []
    by_xref: dict[int, dict] = {}
    pages: list[dict] = []
    img_counter = [0]
    total_words = 0
    total_tables = 0
    total_labels = 0
    total_disagreements = 0
    total_dual_pages = 0
    total_triple_pages = 0
    skipped_masks = 0
    skipped_tiny = 0
    skipped_logos = 0
    warnings: list[str] = []

    for pno in range(n_pages):
        page = doc[pno]
        page_no = pno + 1
        blocks: list[dict] = []
        page_ocr: dict | None = None

        # tables for this chunk of pages (fresh pdfplumber open, see above)
        if pno - tables_chunk_start >= TABLE_CHUNK_PAGES or tables_chunk_start < 0:
            tables_by_page = _tables_for_chunk(path, pno, TABLE_CHUNK_PAGES)
            tables_chunk_start = pno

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
            # scanner-logo check needs the rendered size: a small graphic
            # blown up far beyond its pixels is branding, not content.
            # (Checked again after the record exists, once bytes are known.)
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
            if bbox and is_logo_like_image(
                    info["width"], info["height"],
                    bbox[2] - bbox[0], bbox[3] - bbox[1], len(data)):
                skipped_logos += 1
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

        # --- tables first (geometry only): a vector chart's gridlines
        # look like a table to pdfplumber, so a "table" whose cells are
        # (nearly) all empty is a chart, not a table — it must not veto
        # the chart render or swallow the chart's labels as table lines.
        # Cell text is rebuilt from the position-corrected rawdict lines
        # (never taken from pdfplumber: its order mixes logical and
        # visual order within one table).
        all_tables = tables_by_page.get(pno, [])
        lines, body_size, char_lines = _lines_of_page(
            page, [t["bbox"] for t in all_tables])
        plain = " ".join(ln["text"] for ln in lines)
        page_fa = sum(len(ARABIC_LETTER.findall(ln["text"])) for ln in lines)
        page_lat = sum(len(re.findall(r"[A-Za-z]", ln["text"])) for ln in lines)
        real_tables: list[tuple[dict, list[list[str]]]] = []
        for t in all_tables:
            all_rows: list[list[str]] = []
            for geo_row in t["rows_geo"]:
                cells = [clean_text(_cell_text_from_chars(char_lines, cb))
                         for cb in geo_row]
                all_rows.append(cells)
            n_total = sum(len(r) for r in all_rows)
            n_full = sum(1 for r in all_rows for c in r if c.strip())
            if n_total == 0 or n_full / n_total < 0.4:
                continue  # chart grid / ruling box, not a table
            rows = [r for r in all_rows if any(r)]
            if not rows:
                continue
            # RTL tables read right-to-left: reverse each row to logical order
            flat = " ".join(c for r in rows for c in r)
            if len(ARABIC_LETTER.findall(flat)) > len(re.findall(r"[A-Za-z]", flat)):
                rows = [list(reversed(r)) for r in rows]
            # digits in cells follow the table's language
            if ARABIC_LETTER.search(flat) or re.search(r"[A-Za-z]", flat):
                table_lang = detect_lang(flat)
            else:
                table_lang = "fa" if page_fa >= page_lat else "en"
            rows = [[normalize_digits(c, table_lang) for c in r] for r in rows]
            real_tables.append((t, rows))
        table_bboxes = [t["bbox"] for t, _rows in real_tables]

        # grouped pass-1 blocks: the chart-clip shrink needs paragraph
        # blocks (a short first line of a paragraph is paragraph text,
        # not a label), so group here; the text branch regroups pass-2
        # lines below
        pass1_blocks = _group_lines(
            [ln for ln in lines if not _inside_table(ln["bbox"], table_bboxes)],
            body_size, "fa" if page_fa >= page_lat else "en")

        # --- vector charts (skip clusters that are table ruling lines)
        for b in _vector_chart_images(page, images_dir, img_counter,
                                      table_bboxes, pass1_blocks):
            images.append({"id": b["image_id"], "filename": b["image_id"] + ".png",
                           "page": page_no, "pages": [page_no],
                           "width": b["width"], "height": b["height"],
                           "format": "png", "original": False, "source": "vector"})
            blocks.append(b)

        # --- text (or OCR when the page is effectively empty — or when
        # it is really an image page: one big image holding the text,
        # whose text layer is jumbled)
        dominant_cover, dominant_xref, dominant_rect = _dominant_image(page)
        thin_text = len(plain.strip()) < OCR_MIN_CHARS
        ocr_blocks: list[dict] = []
        render = None
        ocr_status = ""
        ocr_words = 0
        ocr_plausible = 0.0
        ocr_engine_used = "tesseract"
        ocr_detail: dict | None = None
        # lazy import (ketab-ocr is an optional dependency)
        from .ketab import normalize_engine
        if thin_text or dominant_cover >= DOMINANT_IMAGE_COVER:
            # A dominant image page is read from the image itself, but
            # only for Ketab / Microscopy (see _ocr_image): on the page
            # render, Ketab drops the image's text as figure text.
            # Tesseract reads the page render instead — on the raw
            # embedded image its output is worse (garbage tokens, lost
            # words), and the render is also saved as the ocr-render
            # picture. The embedded-images pass above saved the image;
            # when it is missing, fall back to the render for either
            # engine. Dual and triple mode read the image itself too:
            # Ketab is one of their engines, and the render path would
            # drop the image's text for it.
            dom_rec = by_xref.get(dominant_xref) if dominant_xref is not None else None
            if (dominant_cover >= DOMINANT_IMAGE_COVER and dom_rec is not None
                    and dominant_rect is not None
                    and normalize_engine(ocr_engine) in (
                        "ketab", "dual", "triple", "microscopy")):
                (ocr_blocks, ocr_status, ocr_words, ocr_plausible,
                 ocr_engine_used, ocr_detail) = _ocr_image(
                    images_dir / dom_rec["filename"], dominant_rect, ocr_engine,
                    label=f"page-{page_no}-image")
                render = None
            else:
                (ocr_blocks, render, ocr_status, ocr_words, ocr_plausible,
                 ocr_engine_used, ocr_detail) = _ocr_page(
                    page, images_dir, img_counter, ocr_engine)
        # OCR text wins when the page has (almost) no text layer, or
        # when a dominant image OCR'd into substantial plausible text
        # (the image IS the page's content; the layer is jumbled).
        # Otherwise the text layer wins (a full-page photo keeps it).
        use_ocr = thin_text or (
            dominant_cover >= DOMINANT_IMAGE_COVER
            and ocr_status == "ok"
            and ocr_words >= IMAGE_TEXT_MIN_WORDS
            and ocr_plausible >= IMAGE_TEXT_MIN_PLAUSIBLE)
        if use_ocr:
            embedded = sum(1 for b in blocks if b.get("type") == "image")
            if ocr_status == "ok" and embedded > 0 and ocr_plausible < 0.4:
                # a diagram/map/photo page: tesseract read the graphics
                # as letters (plausible fraction ~0.2, real text ~1.0).
                # The images ARE the content — drop the OCR noise
                # instead of showing it as text, and say so in the
                # per-page status (no notice block: the page is not
                # empty, it is a picture).
                ocr_blocks = []
                ocr_words = 0
                ocr_status = "skipped"
            page_ocr = {"status": ocr_status, "words": ocr_words,
                        "engine": ocr_engine_used}
            if ocr_detail is not None:
                # dual/triple mode: reconciliation record (agreement
                # counts + all readings of every disagreed line)
                page_ocr["dual"] = ocr_detail
                total_disagreements += len(
                    ocr_detail.get("disagreements") or [])
                if len(ocr_detail.get("engines_used") or []) == 2:
                    total_dual_pages += 1
                elif len(ocr_detail.get("engines_used") or []) == 3:
                    total_triple_pages += 1
                # mark blocks that hold a disagreed line, so the review
                # UI (pipeline step 2) can highlight them
                for d in ocr_detail.get("disagreements") or []:
                    for b in ocr_blocks:
                        if b.get("type") in ("text", "heading") and b.get("bbox") \
                                and _bboxes_overlap(b["bbox"], d["bbox"]):
                            b["ocr_flagged"] = True
            if not thin_text:
                # the OCR text replaced a jumbled text layer because one
                # big image holds this page's content (see above)
                page_ocr["image_page"] = True
            blocks.extend(ocr_blocks)
            total_words += sum(count_words(b["text"]) for b in ocr_blocks)
            if render:
                render["page"] = page_no
                render["pages"] = [page_no]
                images.append(render)
                blocks.append({"type": "image", "image_id": render["id"],
                               "bbox": [0, 0, round(page.rect.width, 1),
                                        round(page.rect.height, 1)],
                               "width": render["width"], "height": render["height"],
                               "source": "ocr-render"})
            if ocr_status == "empty":
                # never silently image-only: say so on the page itself
                warnings.append(f"صفحهٔ {page_no}: متنی استخراج نشد")
                blocks.append({
                    "type": "text",
                    "text": "متن این صفحه استخراج نشد.",
                    "bbox": [40, 40, round(page.rect.width, 1) - 40, 70],
                    "lang": "fa", "ocr": True, "notice": True,
                    "style": make_style(font_size=13, align="center"),
                })
        else:
            if render:
                # OCR ran (a dominant-image page) but its text was not
                # used — a photo/map/diagram page, so the text layer
                # wins. _ocr_page already wrote the render to disk, and
                # it is not part of the output: remove it so the images
                # directory matches result["images"] exactly.
                (images_dir / render["filename"]).unlink(missing_ok=True)
            # rebuild the lines against the REAL tables only, so chart
            # labels no longer fall inside a phantom table's bbox (and
            # vanish from the text entirely)
            lines, _, _ = _lines_of_page(page, table_bboxes)
            text_blocks = [ln for ln in lines if not _inside_table(ln["bbox"], table_bboxes)]
            grouped = _group_lines(text_blocks, body_size,
                                   "fa" if page_fa >= page_lat else "en")
            blocks.extend(grouped)
            total_words += sum(count_words(b["text"]) for b in grouped if "text" in b)

        # --- tables (real ones only; phantom chart grids were dropped above)
        for t, rows in real_tables:
            total_tables += 1
            blocks.append({"type": "table", "rows": rows,
                           "bbox": [round(v, 1) for v in t["bbox"]]})

        # order blocks in reading order (top-to-bottom; right-to-left
        # within a row band on RTL pages, left-to-right on Latin pages)
        blocks = _sort_blocks_reading_order(blocks)
        # labels drawn on a picture are not paragraphs: attach them to
        # their image so they render at their exact position on it
        n_labels = _attach_image_labels(blocks)
        total_labels += n_labels
        # paragraph spacing from the gaps to the neighbouring blocks
        # (overlay labels are invisible in the flow: skip them here)
        flow = [b for b in blocks if not b.get("overlay_on")]
        prev_bottom: float | None = None
        for i, b in enumerate(flow):
            bb = b.get("bbox")
            if b.get("type") in ("text", "heading") and "style" in b and bb:
                sb = 0.0 if prev_bottom is None else max(0.0, bb[1] - prev_bottom)
                b["style"]["space_before"] = round(sb, 1)
                nxt = flow[i + 1].get("bbox") if i + 1 < len(flow) else None
                sa = 0.0 if not nxt else max(0.0, nxt[1] - bb[3])
                b["style"]["space_after"] = round(sa, 1)
            if bb:
                prev_bottom = bb[3] if prev_bottom is None else max(prev_bottom, bb[3])
        page_entry: dict = {"page": page_no, "blocks": blocks}
        if page_ocr is not None:
            page_entry["ocr"] = page_ocr
        pages.append(page_entry)
        if progress_cb:
            progress_cb(page_no, n_pages)

    doc.close()
    result = {
        "filename": path.name, "filetype": "pdf", "pages": pages,
        "images": images,
        "stats": {"pages": n_pages, "words": total_words,
                  "images": len(images), "tables": total_tables,
                  "labels_on_images": total_labels,
                  "ocr_disagreements": total_disagreements,
                  "ocr_dual_pages": total_dual_pages,
                  "ocr_triple_pages": total_triple_pages,
                  "images_skipped_masks": skipped_masks,
                  "images_skipped_tiny": skipped_tiny,
                  "images_skipped_logos": skipped_logos},
    }
    if warnings:
        result["warnings"] = warnings
    _drop_repeated_margin_lines(result)
    return result

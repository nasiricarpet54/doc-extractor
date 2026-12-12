"""Hidden answer-key signals in exam-question PDFs.

Some four-choice files hide the key inside the question itself: the
correct option is UNDERLINED, set in BOLD/heavier type, or printed in
a DIFFERENT COLOR than its three siblings (standing conventions the
extractor checks on every question file; the Shinion file is the
underline example — born-digital Word PDF, thin filled-rect
underlines, bold stems, all-black spans).

This module is the geometry half of that feature. It reopens the
source PDF (the extraction ``result`` alone does not carry drawings
or pixels) and provides:

* :meth:`HiddenKeyAnalyzer.visual_result` — for a born-digital PDF, a
  result-shaped dict whose blocks are VISUAL lines (spans grouped by
  baseline, reading order restored), each carrying per-option
  ``segments`` (bbox + bold fraction + dominant color per option
  segment on the line). The fragmented block order of the normal
  extraction garbles inline-option layouts (Shinion: 164 rows from
  the extraction result, ~476 from visual lines), so
  ``build_exam_questions`` parses both and keeps the visual parse
  when it is at least as good and hidden signals are present.
* underline segments per page — vector drawings on born-digital
  pages (thin filled rects / horizontal strokes), horizontal-line
  morphology on a 300-DPI render for scanned pages.
* scanned-page pixel stats per option box (ink density / stroke
  width for bold, saturation share for color).

:func:`apply_hidden_keys` then judges each KEYLESS parsed row from
its four sibling options only (stems never count — bold stems with
regular options stay silent). Fail-closed throughout:

* a signal names a letter only when exactly one option stands out;
* 2+ options standing out in one signal, or signals naming
  different options, make the row ambiguous — it stays keyless and
  is counted, never guessed;
* an existing printed key is never touched (only keyless rows are
  judged at all).

``answer_source`` is the strongest agreeing signal, in the order
``underlined`` > ``bold`` > ``colored``.
"""

from __future__ import annotations

import logging
import re
import statistics
from pathlib import Path

logger = logging.getLogger(__name__)

__all__ = ["HiddenKeyAnalyzer", "apply_hidden_keys", "option_markers"]

# An option marker at a word boundary: «الف-», «ب)», «C.». The
# lookbehind keeps a word-final ب/ج/د («کتاب-») from counting.
_MARKER_RE = re.compile(
    r"(?<![^\s])(الف|ب|ج|د|[A-Da-d])\s*[-–—\.\)\(\:]\s*")
_LETTER = {"الف": "A", "ب": "B", "ج": "C", "د": "D",
           "A": "A", "B": "B", "C": "C", "D": "D",
           "a": "A", "b": "B", "c": "C", "d": "D"}
_ARABIC_RE = re.compile(r"[\u0600-\u06FF]")
_BOLD_FONT_RE = re.compile(
    r"bold|black|heavy|semibold|semi-bold|demibold|extrabold", re.I)

# Underline segment acceptance (born-digital, PDF points). The real
# Shinion underlines are 0.24pt-thick filled rects, 30–396pt wide;
# the page border (538pt / 0.72pt) and header rule (513pt) are the
# distractors these bounds exclude.
_UL_MAX_THICK = 0.65
_UL_MIN_WIDTH = 14.0
_UL_MAX_WIDTH = 420.0
_UL_MAX_PAGE_FRAC = 0.88

SCAN_DPI = 300


def option_markers(text: str) -> list[tuple[int, int, str]]:
    """(start, end, letter) of every option marker in a line."""
    return [(m.start(), m.end(), _LETTER[m.group(1)])
            for m in _MARKER_RE.finditer(text or "")]


def _is_bold_span(span: dict) -> bool:
    # PyMuPDF span flags bit 4 (16) = bold; the font name is the
    # backstop for fonts that do not set the flag.
    return bool(span.get("flags", 0) & 16) or bool(
        _BOLD_FONT_RE.search(span.get("font") or ""))


class HiddenKeyAnalyzer:
    """Geometry of one source PDF, computed lazily per page."""

    def __init__(self, pdf_path: str | Path):
        self.pdf_path = Path(pdf_path)
        self._doc = None
        self._pages: dict[int, dict] = {}
        self._visual: dict | None = None
        self._visual_done = False
        self.has_signals = False

    # -- document ----------------------------------------------------
    def _open(self):
        if self._doc is None:
            import pymupdf
            self._doc = pymupdf.open(self.pdf_path)
        return self._doc

    def close(self) -> None:
        if self._doc is not None:
            self._doc.close()
            self._doc = None

    def _page(self, page_no: int) -> dict:
        """Per-page cache: mode ('text'|'scan'), underline segments,
        and (scan pages, on demand) the rendered arrays."""
        if page_no in self._pages:
            return self._pages[page_no]
        info: dict = {"mode": "scan", "segments": [], "image": None}
        try:
            doc = self._open()
            if 1 <= page_no <= doc.page_count:
                page = doc[page_no - 1]
                text = page.get_text("text") or ""
                if len(text.strip()) >= 20:
                    info["mode"] = "text"
                    info["segments"] = self._drawing_segments(page)
                else:
                    info["segments"] = self._scan_segments(page, info)
        except Exception:  # noqa: BLE001 - geometry must never kill a job
            logger.exception("hidden-key page %s failed", page_no)
        self._pages[page_no] = info
        return info

    def page_mode(self, page_no: int | None) -> str:
        if not page_no:
            return "scan"
        return self._page(int(page_no))["mode"]

    def segments(self, page_no: int | None) -> list[list[float]]:
        if not page_no:
            return []
        return self._page(int(page_no))["segments"]

    # -- underline segments ------------------------------------------
    @staticmethod
    def _drawing_segments(page) -> list[list[float]]:
        """Thin horizontal vector segments: filled rects (Word
        underlines) and horizontal strokes."""
        page_w = page.rect.width or 0.0
        out: list[list[float]] = []
        try:
            drawings = page.get_drawings()
        except Exception:  # noqa: BLE001
            return out
        for dr in drawings:
            stroke_w = dr.get("width") or 0.0
            for item in dr.get("items") or []:
                kind = item[0]
                if kind == "re":
                    r = item[1]
                    x0, y0, x1, y1 = r.x0, r.y0, r.x1, r.y1
                    if y1 - y0 > _UL_MAX_THICK:
                        continue
                elif kind == "l":
                    p1, p2 = item[1], item[2]
                    if abs(p1.y - p2.y) > 0.5 or stroke_w > 1.2:
                        continue
                    x0, x1 = min(p1.x, p2.x), max(p1.x, p2.x)
                    y0 = y1 = (p1.y + p2.y) / 2.0
                else:
                    continue
                w = x1 - x0
                if w < _UL_MIN_WIDTH or w > _UL_MAX_WIDTH:
                    continue
                if page_w and w > _UL_MAX_PAGE_FRAC * page_w:
                    continue
                seg = [round(x0, 2), round(y0, 2),
                       round(x1, 2), round(y1, 2)]
                if not any(abs(seg[0] - s[0]) < 1 and abs(seg[1] - s[1]) < 1
                           and abs(seg[2] - s[2]) < 1 for s in out):
                    out.append(seg)
        return out

    def _render(self, page, info: dict):
        """300-DPI BGR render of a scanned page (cached in info)."""
        if info.get("image") is not None:
            return info["image"]
        import cv2
        import numpy as np
        pix = page.get_pixmap(dpi=SCAN_DPI)
        img = np.frombuffer(pix.samples, dtype=np.uint8).reshape(
            pix.height, pix.width, pix.n)
        if pix.n == 4:
            img = cv2.cvtColor(img, cv2.COLOR_RGBA2BGR)
        elif pix.n == 1:
            img = cv2.cvtColor(img, cv2.COLOR_GRAY2BGR)
        else:
            img = cv2.cvtColor(img, cv2.COLOR_RGB2BGR)
        info["image"] = img
        return img

    def _scan_segments(self, page, info: dict) -> list[list[float]]:
        """Horizontal line segments in a scanned page image.

        Morphological horizontal opening keeps long straight runs
        (underlines, rules, table borders); contour shape filters
        (wide, thin, solid) drop text strokes. Which segments are
        underlines is decided later, by position under an option
        box — a separator rule spanning the column is wider than
        any option and fails that match."""
        try:
            import cv2
            img = self._render(page, info)
            gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
            _, ink = cv2.threshold(
                gray, 0, 255, cv2.THRESH_BINARY_INV + cv2.THRESH_OTSU)
            kernel_w = max(25, img.shape[1] // 60)
            horiz = cv2.morphologyEx(
                ink, cv2.MORPH_OPEN,
                cv2.getStructuringElement(cv2.MORPH_RECT, (kernel_w, 1)))
            scale = 72.0 / SCAN_DPI
            out: list[list[float]] = []
            contours, _ = cv2.findContours(
                horiz, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
            for cnt in contours:
                x, y, w, h = cv2.boundingRect(cnt)
                if w < 50 or h > 7 or w < 10 * h:
                    continue
                if cv2.contourArea(cnt) < 0.6 * w * h:
                    continue
                seg = [round(x * scale, 2), round(y * scale, 2),
                       round((x + w) * scale, 2),
                       round((y + h) * scale, 2)]
                if seg[2] - seg[0] <= _UL_MAX_WIDTH:
                    out.append(seg)
            return out
        except Exception:  # noqa: BLE001
            logger.exception("hidden-key scan segments failed")
            return []

    # -- scanned pixel stats ------------------------------------------
    def pixel_stats(self, page_no: int | None,
                    bbox: list[float] | None) -> dict | None:
        """Ink density / stroke width / color share of an option box
        on a scanned page. None when unavailable."""
        if not page_no or not bbox:
            return None
        info = self._page(int(page_no))
        if info["mode"] != "scan":
            return None
        try:
            import cv2
            import numpy as np
            doc = self._open()
            img = self._render(doc[int(page_no) - 1], info)
            scale = SCAN_DPI / 72.0
            x0 = max(0, int(bbox[0] * scale) - 2)
            x1 = min(img.shape[1], int(bbox[2] * scale) + 2)
            y0 = max(0, int(bbox[1] * scale) - 2)
            y1 = min(img.shape[0], int(bbox[3] * scale) + 2)
            if x1 - x0 < 8 or y1 - y0 < 8:
                return None
            crop = img[y0:y1, x0:x1]
            gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)
            hsv = cv2.cvtColor(crop, cv2.COLOR_BGR2HSV)
            # Ink: dark, or saturated (a light color is not dark).
            ink = (gray < 190) | ((hsv[:, :, 1] > 90) & (hsv[:, :, 2] < 250))
            # The underline sits at/below the box bottom: exclude the
            # bottom strip so it cannot inflate the bold measure.
            body = ink[: max(4, int(ink.shape[0] * 0.82)), :]
            ink_px = int(body.sum())
            if ink_px < 30:
                return None
            density = ink_px / float(body.size)
            dist = cv2.distanceTransform(
                body.astype(np.uint8), cv2.DIST_L2, 3)
            stroke = float(dist[body].mean()) * 2.0 / max(1, body.shape[0])
            colored = ink & (hsv[:, :, 1] > 90)
            color_share = float(colored.sum()) / max(1, int(ink.sum()))
            return {"density": density, "stroke": stroke,
                    "color_share": color_share}
        except Exception:  # noqa: BLE001
            logger.exception("hidden-key pixel stats failed")
            return None

    # -- born-digital visual lines -------------------------------------
    def visual_result(self) -> dict | None:
        """Result-shaped dict of visual lines, or None when the PDF
        has no usable text layer (scanned). Also sets
        ``has_signals``: any underline segment, or any option line
        whose segments disagree in bold/color."""
        if self._visual_done:
            return self._visual
        self._visual_done = True
        try:
            doc = self._open()
            pages = []
            total_chars = 0
            for page_no, page in enumerate(doc, 1):
                blocks, chars = self._visual_page(page)
                total_chars += chars
                pages.append({"page": page_no, "blocks": blocks})
                if self._drawing_segments(page):
                    self.has_signals = True
            if not pages or total_chars < 20 * len(pages):
                self._visual = None
                return None
            self._visual = {"filename": self.pdf_path.name,
                            "filetype": "pdf", "pages": pages,
                            "images": []}
            return self._visual
        except Exception:  # noqa: BLE001
            logger.exception("hidden-key visual result failed")
            self._visual = None
            return None

    def _visual_page(self, page) -> tuple[list[dict], int]:
        spans: list[dict] = []
        raw = page.get_text("rawdict")
        for block in raw.get("blocks", []):
            if block.get("type") != 0:
                continue
            for line in block.get("lines", []):
                for span in line.get("spans", []):
                    chars = [c for c in span.get("chars", [])
                             if c.get("c")]
                    if not any(c["c"].strip() for c in chars):
                        continue
                    spans.append({**span, "chars": chars})
        spans.sort(key=lambda s: (s["origin"][1], s["bbox"][0]))
        groups: list[list[dict]] = []
        for span in spans:
            tol = max(2.0, 0.35 * (span.get("size") or 10.0))
            if groups and abs(span["origin"][1]
                              - groups[-1][0]["origin"][1]) <= tol:
                groups[-1].append(span)
            else:
                groups.append([span])
        blocks: list[dict] = []
        total = 0
        for group in groups:
            block = self._visual_line(group)
            if block is not None:
                blocks.append(block)
                total += len(block["text"].strip())
        return blocks, total

    def _visual_line(self, spans: list[dict]) -> dict | None:
        text_all = "".join(c["c"] for s in spans for c in s["chars"])
        rtl = len(_ARABIC_RE.findall(text_all)) >= len(
            re.findall(r"[A-Za-z]", text_all))
        ordered = sorted(spans, key=lambda s: s["bbox"][0],
                         reverse=rtl)
        # Char stream in reading order, with per-char style. A space
        # is inserted between spans when the geometry has a gap (or
        # the span text itself is space-padded).
        chars: list[dict] = []
        prev = None
        for span in ordered:
            if prev is not None:
                gap = (prev["bbox"][0] - span["bbox"][2]) if rtl else (
                    span["bbox"][0] - prev["bbox"][2])
                size = span.get("size") or 10.0
                if gap > 0.22 * size and chars and chars[-1]["c"] != " ":
                    chars.append({"c": " ", "bbox": span["bbox"],
                                  "bold": False, "color": 0})
            bold = _is_bold_span(span)
            color = span.get("color") or 0
            for c in span["chars"]:
                chars.append({"c": c["c"], "bbox": c["bbox"],
                              "bold": bold, "color": color})
            prev = span
        text = "".join(c["c"] for c in chars)
        text = re.sub(r" {2,}", " ", text)
        if not text.strip():
            return None
        # Rebuild the char stream to match the collapsed text: the
        # collapse only removed duplicate spaces, so walk both.
        if len(text) != len(chars):
            kept, i = [], 0
            for c in chars:
                if c["c"] == " " and kept and kept[-1]["c"] == " ":
                    continue
                kept.append(c)
                i += 1
            chars = kept[:len(text)]
        solid = [c for c in chars if c["c"].strip()]
        if not solid:
            return None
        bbox = [round(min(c["bbox"][0] for c in solid), 1),
                round(min(c["bbox"][1] for c in solid), 1),
                round(max(c["bbox"][2] for c in solid), 1),
                round(max(c["bbox"][3] for c in solid), 1)]
        segments = self._line_segments(text, chars)
        if len(segments) >= 2:
            bolds = {round(s["bold_frac"]) for s in segments}
            colors = {s["color"] for s in segments}
            if len(bolds) > 1 or len(colors) > 1:
                self.has_signals = True
        elif len(segments) == 1 and (segments[0]["bold_frac"] >= 0.6
                                     or segments[0]["color"]):
            # A lone bold/colored option line is only a signal in
            # context of its siblings; count it so the visual parse
            # (which carries segment geometry) is preferred.
            self.has_signals = True
        style = {"font_size": None,
                 "bold": (sum(1 for c in solid if c["bold"])
                          >= 0.6 * len(solid)),
                 "italic": False,
                 "color": self._dominant_color(solid),
                 "align": "right" if rtl else "left"}
        block = {"type": "text", "text": text.strip(), "bbox": bbox,
                 "lang": "fa" if rtl else "en", "style": style,
                 "lines": [{"text": text.strip(), "bbox": bbox,
                            "style": style}]}
        if segments:
            block["segments"] = segments
        return block

    @staticmethod
    def _dominant_color(chars: list[dict]) -> int:
        counts: dict[int, int] = {}
        for c in chars:
            counts[c["color"]] = counts.get(c["color"], 0) + 1
        return max(counts, key=counts.get) if counts else 0

    def _line_segments(self, text: str, chars: list[dict]) -> list[dict]:
        """Option segments of one visual line: bbox + bold fraction +
        dominant color per «الف- …» segment. ``text`` is the stripped
        line; ``chars`` aligns with the unstripped text, so offset by
        the leading-space count."""
        stripped = text.strip()
        offset = len(text) - len(text.lstrip())
        markers = option_markers(stripped)
        segments = []
        for i, (start, _end, letter) in enumerate(markers):
            stop = markers[i + 1][0] if i + 1 < len(markers) \
                else len(stripped)
            seg_chars = [c for c in chars[offset + start:offset + stop]
                         if c["c"].strip()]
            if not seg_chars:
                continue
            segments.append({
                "letter": letter,
                "text": stripped[start:stop].strip(),
                "bbox": [round(min(c["bbox"][0] for c in seg_chars), 1),
                         round(min(c["bbox"][1] for c in seg_chars), 1),
                         round(max(c["bbox"][2] for c in seg_chars), 1),
                         round(max(c["bbox"][3] for c in seg_chars), 1)],
                "bold_frac": round(
                    sum(1 for c in seg_chars if c["bold"])
                    / len(seg_chars), 3),
                "color": self._dominant_color(seg_chars),
            })
        return segments


# ----------------------------------------------------------------------
# judging parsed rows
# ----------------------------------------------------------------------

def _segment_matches_option(seg: list[float], bbox: list[float]) -> bool:
    """True when an underline segment sits under an option box:
    vertically just below the baseline (inside the descender zone
    to half a line-height below the box), horizontally overlapping
    the option, and not wider than the option itself (a column
    separator / table border is)."""
    if not bbox or len(bbox) != 4:
        return False
    x0, y0, x1, y1 = bbox
    h = max(1.0, y1 - y0)
    w = max(1.0, x1 - x0)
    seg_w = seg[2] - seg[0]
    seg_cy = (seg[1] + seg[3]) / 2.0
    if not (y0 + 0.5 * h <= seg_cy <= y1 + 0.55 * h):
        return False
    overlap = min(x1, seg[2]) - max(x0, seg[0])
    if overlap < 0.5 * seg_w or overlap < 0.25 * w:
        return False
    if seg_w > 1.35 * w + 10.0:
        return False
    return True


def _option_observations(row: dict, line_meta: list) -> list[dict]:
    """Per-option geometry/style from the row's option line refs.

    Each observation: {page, bboxes (primary + continuations),
    bold_frac|None, color|None}. Geometry comes from the visual
    line's option segment when present, else the whole line box."""
    obs: list[dict] = []
    refs = row.get("_option_refs") or []
    for i in range(4):
        entry = {"page": row.get("source_page"), "bboxes": [],
                 "bold_frac": None, "color": None}
        option_refs = refs[i] if i < len(refs) else []
        for j, (line_idx, ordinal) in enumerate(option_refs):
            meta = line_meta[line_idx] \
                if 0 <= line_idx < len(line_meta) else None
            if not meta:
                continue
            if j == 0:
                entry["page"] = meta.get("page") or entry["page"]
            segments = meta.get("segments") or []
            if ordinal is not None and ordinal < len(segments):
                seg = segments[ordinal]
                entry["bboxes"].append(seg["bbox"])
                if j == 0:
                    entry["bold_frac"] = seg.get("bold_frac")
                    entry["color"] = seg.get("color")
            elif meta.get("bbox"):
                entry["bboxes"].append(meta["bbox"])
                if j == 0:
                    style = meta.get("style") or {}
                    if style.get("bold") is not None:
                        entry["bold_frac"] = 1.0 if style["bold"] else 0.0
                    entry["color"] = style.get("color") or 0
        obs.append(entry)
    return obs


def _underline_verdict(obs: list[dict],
                       analyzer: HiddenKeyAnalyzer | None):
    """Letter / 'ambiguous' / None from underline segments."""
    if analyzer is None:
        return None
    marked = []
    for i, entry in enumerate(obs):
        segs = analyzer.segments(entry["page"])
        if any(_segment_matches_option(seg, bbox)
               for seg in segs for bbox in entry["bboxes"]):
            marked.append(i)
    if len(marked) == 1:
        return "ABCD"[marked[0]]
    if len(marked) >= 2:
        return "ambiguous"
    return None


def _bold_verdict_text(obs: list[dict]):
    fracs = [e["bold_frac"] for e in obs]
    if any(f is None for f in fracs):
        return None
    bold = [i for i, f in enumerate(fracs) if f >= 0.6]
    regular = [i for i, f in enumerate(fracs) if f <= 0.3]
    if len(bold) == 1 and len(regular) == 3:
        return "ABCD"[bold[0]]
    if 2 <= len(bold) <= 3 and regular:
        return "ambiguous"
    return None  # all bold / all regular / unclear: silent


def _color_verdict_text(obs: list[dict]):
    colors = [e["color"] for e in obs]
    if any(c is None for c in colors):
        return None
    distinct = set(colors)
    if len(distinct) == 1:
        return None
    for i, c in enumerate(colors):
        others = [colors[j] for j in range(4) if j != i]
        if len(set(others)) == 1 and c != others[0]:
            return "ABCD"[i]
    return "ambiguous"


def _bold_verdict_scan(obs: list[dict], analyzer) -> str | None:
    stats = [analyzer.pixel_stats(e["page"], e["bboxes"][0])
             if e["bboxes"] else None for e in obs]
    if any(s is None for s in stats):
        return None
    densities = [s["density"] for s in stats]
    strokes = [s["stroke"] for s in stats]
    order = sorted(range(4), key=lambda i: densities[i], reverse=True)
    top, second = order[0], order[1]
    others_d = statistics.median(
        [densities[i] for i in range(4) if i != top])
    others_s = statistics.median(
        [strokes[i] for i in range(4) if i != top])
    # A clear margin on BOTH measures; scan noise stays silent.
    if (densities[top] >= 1.30 * others_d
            and densities[top] >= 1.18 * densities[second]
            and strokes[top] >= 1.15 * others_s):
        return "ABCD"[top]
    return None


def _color_verdict_scan(obs: list[dict], analyzer):
    stats = [analyzer.pixel_stats(e["page"], e["bboxes"][0])
             if e["bboxes"] else None for e in obs]
    if any(s is None for s in stats):
        return None
    shares = [s["color_share"] for s in stats]
    colored = [i for i, s in enumerate(shares) if s >= 0.35]
    if len(colored) == 1 and all(
            shares[j] <= 0.15 for j in range(4) if j != colored[0]):
        return "ABCD"[colored[0]]
    if len(colored) >= 2:
        return "ambiguous"
    return None  # grayscale scan / no standout: silent


def apply_hidden_keys(rows: list[dict], line_meta: list,
                      analyzer: HiddenKeyAnalyzer | None) -> int:
    """Fill keyless rows from hidden signals; return the ambiguous
    count. Rows with a printed key are never touched. A filled row
    gets ``correct_option`` + ``answer_source``; an ambiguous row
    stays keyless and is flagged ``_hidden_ambiguous``."""
    ambiguous = 0
    filled = 0
    silent: list[dict] = []
    for row in rows:
        if row.get("correct_option"):
            continue
        obs = _option_observations(row, line_meta)
        if not any(e["bboxes"] for e in obs):
            continue
        page = obs[0]["page"] or row.get("source_page")
        scanned = analyzer is not None and \
            analyzer.page_mode(page) == "scan"
        verdicts = {
            "underlined": _underline_verdict(obs, analyzer),
            "bold": (_bold_verdict_scan(obs, analyzer) if scanned
                     else _bold_verdict_text(obs)),
            "colored": (_color_verdict_scan(obs, analyzer) if scanned
                        else _color_verdict_text(obs)),
        }
        named = {src: v for src, v in verdicts.items() if v}
        if not named:
            silent.append(row)
            continue
        letters = {v for v in named.values() if v != "ambiguous"}
        if "ambiguous" in named.values() or len(letters) != 1:
            row["_hidden_ambiguous"] = True
            ambiguous += 1
            continue
        row["correct_option"] = letters.pop()
        filled += 1
        for src in ("underlined", "bold", "colored"):
            if verdicts[src]:
                row["answer_source"] = src
                break
    if filled:
        # The file demonstrably marks its keys, so a keyless row
        # with NO signal standing out is ambiguous too (its mark is
        # missing or unreadable) — counted, never guessed. In a
        # file with no hidden keys at all, silence is just silence.
        for row in silent:
            row["_hidden_ambiguous"] = True
            ambiguous += 1
    return ambiguous

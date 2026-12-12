"""Dual-engine OCR: run Ketab AND Tesseract on an OCR-needed page and
reconcile the two readings (pipeline step 1, agreed 2026-12-10).

Rules (see ~/workspace/doc-extractor/QUEUE-extraction-pipeline.md):
- text layer first: this module is only called for pages that NEED OCR
  (thin text layer or a dominant text-bearing image). A clean digital
  page never reaches here.
- agreement -> accept: a line both engines read identically is accepted.
- disagreement -> flag: a line the engines read differently (or that
  only one engine saw) is kept with BOTH readings in the output and
  flagged for review. The accepted text for a disagreed line is the
  Ketab reading (measured more accurate on printed Persian); the
  Tesseract reading stays beside it as the alternate.
- numbers are never auto-resolved: a disagreement where either reading
  contains a digit gets needs_review=True — a human decides, never AI.
- a missing/failed engine degrades to the other one, honestly recorded
  (see compare_readings' detail dict); an empty page is never shipped
  silently — the caller keeps its existing "empty" handling.

Triple-engine OCR (added 2026-12-11, see app/extract/microscopy.py)
extends the same idea to three engines (Ketab + Tesseract + Bina
Microscopy): a line is accepted when >=2 engines read it identically;
Ketab stays primary (its reading is accepted on disagreement when
Ketab saw the line); Microscopy's known weakness with thousands
separators (۷۰۰٬۰۰۰ read as ۷٬۰۰۰٬۰۰۰, an extra zero) is why a number
disagreement is never auto-resolved. See compare_three_readings.

The OCR line pipeline is split here so both engines share it exactly:
``clean_ocr_lines`` (clean + filter + reading-order sort) and
``merge_lines_to_blocks`` (paragraph merge). ``_group_ocr_lines`` in
app/extract/pdf.py is the same two steps composed, kept for the
single-engine path — behaviour unchanged.
"""

from __future__ import annotations

import re

from .common import (ARABIC_LETTER, clean_text, detect_align,
                     detect_lang, fix_align_side_only, is_garbage_ocr_line,
                     is_low_quality_ocr_line, make_style, normalize_digits,
                     normalize_math_operators, normalize_text,
                     repair_persian_zwnj)

# Must match OCR_DPI in app/extract/pdf.py: raw OCR bboxes arrive in
# render pixels at this DPI and are converted to points here.
OCR_DPI = 300

# A line that makes its block exam-like (numbered stem / option
# marker) — such blocks keep per-line bboxes for hidden-key
# detection (app/hidden_keys.py).
_QUESTION_LIKE_RE = re.compile(
    r"^\s*[-–—]?\s*[0-9۰-۹٠-٩]+\s*[\.\)\-ـ]\s|"
    r"(?<![^\s])(الف|ب|ج|د|[A-Da-d])\s*[-–—\.\)\(\:]")


def _median(values: list[float]) -> float:
    if not values:
        return 11.0
    s = sorted(values)
    n = len(s)
    return s[n // 2] if n % 2 else (s[n // 2 - 1] + s[n // 2]) / 2


def _sort_lines_reading_order(lines: list[dict]) -> list[dict]:
    """Order lines as they are read: top to bottom; within one visual
    row band, right-to-left for RTL lines and left-to-right for Latin
    lines (a two-column page reads column by column, not across)."""
    if not lines:
        return lines
    med_size = _median([ln["size"] for ln in lines])
    band_h = max(6.0, 0.5 * med_size)
    ordered = sorted(lines, key=lambda ln: (ln["bbox"][1] + ln["bbox"][3]) / 2)
    bands: list[list[dict]] = []
    for ln in ordered:
        cy = (ln["bbox"][1] + ln["bbox"][3]) / 2
        if bands:
            bcy = sum((b["bbox"][1] + b["bbox"][3]) / 2 for b in bands[-1]) / len(bands[-1])
            if abs(cy - bcy) <= band_h:
                bands[-1].append(ln)
                continue
        bands.append([ln])
    out: list[dict] = []
    for band in bands:
        fa = sum(len(ARABIC_LETTER.findall(b["text"])) for b in band)
        lat = sum(len(re.findall(r"[A-Za-z]", b["text"])) for b in band)
        if fa >= lat:
            out.extend(sorted(band, key=lambda ln: -ln["bbox"][0]))
        else:
            out.extend(sorted(band, key=lambda ln: ln["bbox"][0]))
    return out


def _x_overlap(a: list[float], b: list[float]) -> float:
    """Horizontal overlap of two bboxes as a fraction of the smaller width."""
    ox = max(0.0, min(a[2], b[2]) - max(a[0], b[0]))
    w = min(a[2] - a[0], b[2] - b[0])
    return ox / max(1.0, w)


def clean_ocr_lines(raw: list[dict], page_lang: str) -> list[dict]:
    """Clean one engine's raw OCR lines: normalize text, drop garbage /
    watermark / low-confidence lines, convert bboxes to points, sort in
    reading order. Returns lines {"text", "bbox", "lang", "size"}.

    This is the first half of the old _group_ocr_lines; both engines go
    through exactly this, so a comparison between them is fair.
    """
    lines: list[dict] = []
    for b in raw:
        x0, y0, x1, y1 = [v * 72.0 / OCR_DPI for v in b["bbox_px"]]
        text = clean_text(normalize_text(b["text"]))
        if not text:
            continue
        if is_garbage_ocr_line(text, page_lang):
            continue
        if is_low_quality_ocr_line(text, b.get("conf", 100.0)):
            continue
        lang = detect_lang(text)
        text = normalize_digits(text, lang)
        text = normalize_math_operators(text)
        text = repair_persian_zwnj(text)
        if not text.strip():
            continue
        lines.append({"text": text, "bbox": [round(v, 1) for v in (x0, y0, x1, y1)],
                      "lang": lang})
    if not lines:
        return []
    return _sort_lines_reading_order(
        [{**ln, "size": ln["bbox"][3] - ln["bbox"][1]} for ln in lines])


def merge_lines_to_blocks(lines: list[dict]) -> list[dict]:
    """Merge reading-ordered cleaned lines into paragraph blocks.

    Second half of the old _group_ocr_lines: lines merge into a
    paragraph when the vertical gap is small and they share the text
    column. Input lines must already be in reading order (see
    clean_ocr_lines); the output blocks are the same shape
    _group_ocr_lines returned.
    """
    blocks: list[dict] = []
    for ln in lines:
        if blocks and blocks[-1]["type"] == "text":
            prev = blocks[-1]
            gap = ln["bbox"][1] - prev["bbox"][3]
            if gap < max(8.0, 0.9 * (ln["bbox"][3] - ln["bbox"][1])) and \
                    _x_overlap(ln["bbox"], prev["bbox"]) >= 0.3:
                prev["text"] += "\n" + ln["text"]
                prev["bbox"] = [min(prev["bbox"][0], ln["bbox"][0]),
                                min(prev["bbox"][1], ln["bbox"][1]),
                                max(prev["bbox"][2], ln["bbox"][2]),
                                max(prev["bbox"][3], ln["bbox"][3])]
                prev["_langs"].append(ln["lang"])
                prev["_lines"].append(ln)
                continue
        blocks.append({"type": "text", "text": ln["text"], "bbox": ln["bbox"],
                       "lang": ln["lang"], "ocr": True, "_langs": [ln["lang"]],
                       "_lines": [ln]})
    for b in blocks:
        langs = b.pop("_langs")
        block_lines = b.pop("_lines")
        # Hidden-key geometry: a block that looks like exam material
        # (a numbered stem or an option marker) keeps its per-line
        # bboxes, so the exam parser can locate each option on the
        # scanned page. Other blocks stay lean.
        if any(_QUESTION_LIKE_RE.search(ln["text"])
               for ln in block_lines):
            b["lines"] = [{"text": ln["text"], "bbox": ln["bbox"]}
                          for ln in block_lines]
        b["lang"] = "fa" if langs.count("fa") >= langs.count("en") else "en"
        est_size = round((b["bbox"][3] - b["bbox"][1]) / 1.2, 1)
        n_lines = b["text"].count("\n") + 1
        align = "right" if b["lang"] == "fa" else "left"
        # multi-line OCR paragraphs are justified, like print paragraphs
        if n_lines > 1:
            align = "justify"
        b["style"] = make_style(
            font_size=est_size if est_size > 0 else None, align=align)
    if blocks:
        col_x0 = min(b["bbox"][0] for b in blocks)
        col_x1 = max(b["bbox"][2] for b in blocks)
        for b in blocks:
            # geometry refines the side only when it clearly disagrees
            geo = detect_align(b["bbox"][0], b["bbox"][2], col_x0, col_x1)
            if geo == "center":
                b["style"]["align"] = "center"
            else:
                b["style"]["align"] = fix_align_side_only(
                    b["style"]["align"], b["lang"])
    return blocks


def _same_text(a: str, b: str) -> bool:
    """Text equality for agreement: whitespace-collapsed exact match.

    Both readings already went through the same cleaning, so a
    difference here is a real reading difference (a letter, a digit,
    a ZWNJ) — not a spacing artifact.
    """
    return " ".join((a or "").split()) == " ".join((b or "").split())


def needs_human_review(ketab_text: str, tesseract_text: str) -> bool:
    """True when a disagreement must go to a human: either reading
    contains a digit. A changed number in math is a wrong question /
    answer, so numbers are never auto-resolved (not even by AI)."""
    return any(ch.isdigit() for ch in (ketab_text or "") + (tesseract_text or ""))


def align_line_pairs(ketab_lines: list[dict],
                     tesseract_lines: list[dict]) -> list[tuple[dict | None, dict | None]]:
    """Match the two engines' cleaned lines into row pairs.

    Two lines pair when their vertical centres are in the same row band
    and they overlap horizontally. Each line pairs at most once
    (greedy, nearest centre first); an unpaired line pairs with None —
    a line only one engine saw, which is itself a disagreement.
    """
    used = [False] * len(tesseract_lines)
    pairs: list[tuple[dict | None, dict | None]] = []
    for a in ketab_lines:
        acy = (a["bbox"][1] + a["bbox"][3]) / 2
        ah = a["bbox"][3] - a["bbox"][1]
        best: int | None = None
        best_score: float | None = None
        for j, b in enumerate(tesseract_lines):
            if used[j]:
                continue
            bcy = (b["bbox"][1] + b["bbox"][3]) / 2
            bh = b["bbox"][3] - b["bbox"][1]
            if abs(acy - bcy) > max(0.5 * min(ah, bh), 4.0):
                continue
            if _x_overlap(a["bbox"], b["bbox"]) < 0.2:
                continue
            score = abs(acy - bcy)
            if best is None or score < best_score:
                best, best_score = j, score
        if best is None:
            pairs.append((a, None))
        else:
            used[best] = True
            pairs.append((a, tesseract_lines[best]))
    for j, b in enumerate(tesseract_lines):
        if not used[j]:
            pairs.append((None, b))
    return pairs


def compare_readings(ketab_raw: list[dict], tesseract_raw: list[dict],
                     page_lang: str) -> tuple[list[dict], dict]:
    """Reconcile the two engines' raw OCR lines for one page.

    Returns (consensus_lines, detail). consensus_lines are cleaned
    lines in reading order, ready for merge_lines_to_blocks: agreed
    lines as read, disagreed lines with the Ketab text (primary) and
    single-engine lines kept. detail is the additive record stored on
    the page (see the pipeline spec):
    {"engines_used", "primary", "degraded", "agreement", "disagreements"}
    — disagreements keep BOTH readings with their bbox.
    """
    k_lines = clean_ocr_lines(ketab_raw, page_lang)
    t_lines = clean_ocr_lines(tesseract_raw, page_lang)
    pairs = align_line_pairs(k_lines, t_lines)
    consensus: list[dict] = []
    disagreements: list[dict] = []
    agreed = 0
    for k, t in pairs:
        if k is not None and t is not None:
            if _same_text(k["text"], t["text"]):
                agreed += 1
                consensus.append(k)
            else:
                consensus.append(k)
                disagreements.append({
                    "bbox": k["bbox"], "ketab": k["text"],
                    "tesseract": t["text"],
                    "needs_review": needs_human_review(k["text"], t["text"]),
                })
        elif k is not None:
            consensus.append(k)
            disagreements.append({
                "bbox": k["bbox"], "ketab": k["text"], "tesseract": "",
                "needs_review": needs_human_review(k["text"], ""),
            })
        else:  # tesseract-only line
            consensus.append(t)
            disagreements.append({
                "bbox": t["bbox"], "ketab": "", "tesseract": t["text"],
                "needs_review": needs_human_review("", t["text"]),
            })
    detail = {
        "engines_used": ["ketab", "tesseract"],
        "primary": "ketab",
        "degraded": False,
        "agreement": {"lines": len(pairs), "agreed": agreed,
                      "disagreed": len(disagreements)},
        "disagreements": disagreements,
    }
    if consensus:
        consensus = _sort_lines_reading_order(consensus)
    return consensus, detail


def _align_triples(k_lines: list[dict], t_lines: list[dict],
                   m_lines: list[dict]
                   ) -> list[tuple[dict | None, dict | None, dict | None]]:
    """Merge the three engines' cleaned lines into row triples.

    Pairwise alignment first (the same row-band + horizontal-overlap
    rule as align_line_pairs): ketab<->tesseract and
    ketab<->microscopy, then tesseract-only lines against the
    still-unused microscopy lines. Each line appears in at most one
    triple; a line only one engine saw triples with None — itself a
    disagreement.
    """
    pairs_kt = align_line_pairs(k_lines, t_lines)
    pairs_km = align_line_pairs(k_lines, m_lines)
    m_by_k: dict[int, dict] = {}
    used_m: set[int] = set()
    for k, m in pairs_km:
        if k is not None and m is not None:
            m_by_k[id(k)] = m
            used_m.add(id(m))
    triples: list[tuple[dict | None, dict | None, dict | None]] = []
    t_only: list[dict] = []
    for k, t in pairs_kt:
        if k is not None:
            triples.append((k, t, m_by_k.get(id(k))))
        elif t is not None:
            t_only.append(t)
    m_unused = [m for m in m_lines if id(m) not in used_m]
    for t, m in align_line_pairs(t_only, m_unused):
        triples.append((None, t, m))
    return triples


def compare_three_readings(ketab_raw: list[dict], tesseract_raw: list[dict],
                           microscopy_raw: list[dict],
                           page_lang: str) -> tuple[list[dict], dict]:
    """Reconcile the three engines' raw OCR lines for one page.

    Same contract as compare_readings, with 2-of-3 voting:
    - a line is accepted when >= 2 engines read it identically
      (_same_text); the accepted text is the Ketab reading when Ketab
      is among the agreers, else the majority reading.
    - a line no two engines agree on (all differ, or seen by one
      engine only) is kept and flagged with ALL readings; the accepted
      text is the Ketab reading when Ketab saw the line, else the
      primary engine's reading (see below).
    - numbers are never auto-resolved: needs_review is True when any
      reading contains a digit (via needs_human_review over every
      pair of readings) — a human decides, never AI.
    - primary is "ketab" when Ketab produced lines; otherwise the
      present engine whose lines agreed most with the other engines
      (ties break toward Tesseract, then Microscopy) — recorded so the
      caller knows whose reading the disagreed lines carry.
    - "degraded" is False here (this function reconciles whatever it
      is given); the caller sets it when fewer than three engines ran.

    Returns (consensus_lines, detail). consensus_lines are cleaned
    lines in reading order, ready for merge_lines_to_blocks; detail is
    the additive record stored on the page:
    {"engines_used", "primary", "degraded", "agreement", "disagreements"}
    — disagreements keep ALL THREE readings with their bbox.
    """
    k_lines = clean_ocr_lines(ketab_raw, page_lang)
    t_lines = clean_ocr_lines(tesseract_raw, page_lang)
    m_lines = clean_ocr_lines(microscopy_raw, page_lang)
    triples = _align_triples(k_lines, t_lines, m_lines)
    present = [name for name, raw in
               (("ketab", ketab_raw), ("tesseract", tesseract_raw),
                ("microscopy", microscopy_raw)) if raw]
    agree_count = {"ketab": 0, "tesseract": 0, "microscopy": 0}
    consensus: list[dict] = []
    disagreements: list[dict] = []
    agreed = 0
    for k, t, m in triples:
        readings = [("ketab", k), ("tesseract", t), ("microscopy", m)]
        present_readings = [(name, ln) for name, ln in readings
                            if ln is not None]
        groups: dict[str, list[tuple[str, dict]]] = {}
        for name, ln in present_readings:
            groups.setdefault(" ".join(ln["text"].split()), []).append((name, ln))
        best = max(groups.values(), key=len)
        if len(best) >= 2:
            agreed += 1
            for name, _ln in best:
                agree_count[name] += 1
            names = {name for name, _ln in best}
            if "ketab" in names:
                consensus.append(k)
            else:
                # majority reading; Tesseract's line carries it (the
                # Microscopy line only when Tesseract did not see it)
                consensus.append(t if t is not None else m)
            continue
        # no majority: keep the line, flag it with ALL readings
        accepted = k if k is not None else (t if t is not None else m)
        consensus.append(accepted)
        texts = {name: (ln["text"] if ln is not None else "")
                 for name, ln in readings}
        disagreements.append({
            "bbox": accepted["bbox"],
            "ketab": texts["ketab"],
            "tesseract": texts["tesseract"],
            "microscopy": texts["microscopy"],
            "needs_review": (
                needs_human_review(texts["ketab"], texts["tesseract"])
                or needs_human_review(texts["ketab"], texts["microscopy"])
                or needs_human_review(texts["tesseract"], texts["microscopy"])),
        })
    if "ketab" in present:
        primary = "ketab"
    elif "tesseract" in present and "microscopy" in present:
        primary = ("tesseract"
                   if agree_count["tesseract"] >= agree_count["microscopy"]
                   else "microscopy")
    elif "tesseract" in present:
        primary = "tesseract"
    elif "microscopy" in present:
        primary = "microscopy"
    else:
        primary = "ketab"
    detail = {
        "engines_used": present,
        "primary": primary,
        "degraded": False,
        "agreement": {"lines": len(triples), "agreed": agreed,
                      "disagreed": len(disagreements)},
        "disagreements": disagreements,
    }
    if consensus:
        consensus = _sort_lines_reading_order(consensus)
    return consensus, detail


def dual_cell_text(ketab_lines: list[dict], tesseract_lines: list[dict],
                   cell_bbox: list[float]) -> dict:
    """One table cell's text from both engines' cleaned lines.

    The lines are the page's cleaned OCR lines (bboxes in points);
    a line belongs to the cell when its centre falls inside the cell
    bbox (same rule as the text-layer cell rebuild). Returns
    {"text", "agreement", "ketab", "tesseract"} with agreement
    "agree" / "disagree" / "empty"; on disagreement the accepted text
    is the Ketab reading ("" when Ketab read nothing there) and
    needs_review follows the digit rule. Wired into table extraction
    in pipeline step 4; tested here from step 1.
    """
    x0, top, x1, bottom = cell_bbox

    def _in_cell(lines: list[dict]) -> str:
        parts: list[tuple[float, str]] = []
        for ln in lines:
            cx = (ln["bbox"][0] + ln["bbox"][2]) / 2
            cy = (ln["bbox"][1] + ln["bbox"][3]) / 2
            if x0 - 2 <= cx <= x1 + 2 and top - 2 <= cy <= bottom + 2:
                parts.append((cy, ln["text"]))
        parts.sort(key=lambda p: p[0])
        return "\n".join(t for _cy, t in parts)

    k = _in_cell(ketab_lines)
    t = _in_cell(tesseract_lines)
    if not k and not t:
        return {"text": "", "agreement": "empty", "ketab": "", "tesseract": ""}
    if _same_text(k, t):
        return {"text": k, "agreement": "agree", "ketab": k, "tesseract": t}
    return {"text": k if k else t, "agreement": "disagree",
            "ketab": k, "tesseract": t,
            "needs_review": needs_human_review(k, t)}

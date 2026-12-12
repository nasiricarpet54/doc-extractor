"""Hidden answer-key signals: underline / bold / different color.

Synthetic fixtures generated in-test:

* born-digital PDFs (PyMuPDF text + drawn underline rects, bold
  font, colored span) run through the real extraction + build;
* a scanned-style image PDF (rendered text + underlines as one page
  image, TWO columns, a column separator rule as distractor) with
  an OCR-shaped result carrying per-line bboxes;
* ambiguity (zero / two underlined, signal conflict), agreement
  (underline+bold on one option), printed-key precedence, and the
  Shinion regression shape (bold stems, regular options: the bold
  detector must stay silent).

Every test here fails without the hidden-key feature: the rows
would stay keyless and be rejected.
"""

from __future__ import annotations

from pathlib import Path

import pymupdf
import pytest

from app.exam_questions import build_exam_questions
from app.extract.pdf import extract_pdf

OPTS = ["alpha one", "bravo two", "charlie three", "delta four"]


def _born_digital_pdf(path: Path, questions: list[dict]) -> Path:
    """One page; each question: stem line + 4 option lines.

    Question dict keys: stem, options (default OPTS), underline
    (option indices), bold (option indices), stem_bold, color
    ({index: (r, g, b)}), inline (all options on one line)."""
    doc = pymupdf.open()
    page = doc.new_page(width=595, height=842)
    y = 80.0
    for n, q in enumerate(questions, 1):
        page.insert_text(
            (72, y), f"{n}. {q.get('stem', 'Which one is right?')}",
            fontsize=12,
            fontname="hebo" if q.get("stem_bold") else "helv")
        y += 22
        options = q.get("options", OPTS)
        if q.get("inline"):
            line = "   ".join(f"{'ABCD'[i]}) {t}"
                               for i, t in enumerate(options))
            page.insert_text((72, y), line, fontsize=12, fontname="helv")
            for i in q.get("underline", []):
                seg = f"{'ABCD'[i]}) {options[i]}"
                x0 = 72 + pymupdf.get_text_length(
                    line[:line.index(seg)], fontsize=12)
                w = pymupdf.get_text_length(seg, fontsize=12)
                page.draw_rect(pymupdf.Rect(x0, y + 3, x0 + w, y + 3.4),
                               fill=(0, 0, 0), width=0)
            y += 34
            continue
        for i, text in enumerate(options):
            label = f"{'ABCD'[i]}) {text}"
            color = (q.get("color") or {}).get(i, (0, 0, 0))
            page.insert_text(
                (72, y), label, fontsize=12, color=color,
                fontname="hebo" if i in q.get("bold", []) else "helv")
            if i in q.get("underline", []):
                w = pymupdf.get_text_length(label, fontsize=12)
                page.draw_rect(pymupdf.Rect(72, y + 3, 72 + w, y + 3.4),
                               fill=(0, 0, 0), width=0)
            y += 20
        y += 14
    doc.save(path)
    doc.close()
    return path


def _build(tmp_path: Path, pdf: Path, **spec_extra) -> dict:
    result = extract_pdf(pdf, tmp_path / "out")
    spec = {"mode": "extract", "grade": "g", "subject": "s",
            "chapter": "", "count": 8,
            "source_pdf_path": str(pdf), **spec_extra}
    return build_exam_questions(result, spec, None)


def test_born_digital_underline_is_the_key(tmp_path):
    pdf = _born_digital_pdf(tmp_path / "u.pdf", [{"underline": [1]}])
    out = _build(tmp_path, pdf)
    assert out["counts"]["accepted"] == 1
    q = out["questions"][0]
    assert q["correct_option"] == "B"
    assert q["answer_source"] == "underlined"
    assert out["counts"]["hidden_keys"] == 1
    assert out["counts"]["underline_keys"] == 1
    assert out["counts"]["bold_keys"] == 0
    assert out["counts"]["color_keys"] == 0
    assert out["counts"]["hidden_key_ambiguous"] == 0
    assert out["counts"]["underline_ambiguous"] == 0


def test_born_digital_inline_options_underline(tmp_path):
    pdf = _born_digital_pdf(tmp_path / "i.pdf",
                            [{"inline": True, "underline": [2]}])
    out = _build(tmp_path, pdf)
    assert out["counts"]["accepted"] == 1
    assert out["questions"][0]["correct_option"] == "C"
    assert out["questions"][0]["answer_source"] == "underlined"


def test_born_digital_bold_and_color_keys(tmp_path):
    pdf = _born_digital_pdf(tmp_path / "bc.pdf", [
        {"bold": [2]},
        {"color": {3: (0.8, 0.0, 0.0)}},
    ])
    out = _build(tmp_path, pdf)
    assert [q["correct_option"] for q in out["questions"]] == ["C", "D"]
    assert [q["answer_source"] for q in out["questions"]] == \
        ["bold", "colored"]
    assert out["counts"]["hidden_keys"] == 2
    assert out["counts"]["bold_keys"] == 1
    assert out["counts"]["color_keys"] == 1
    assert out["counts"]["underline_keys"] == 0


def test_bold_stems_regular_options_stay_silent(tmp_path):
    # Shinion shape: bold stems are NOT the key. Q1's key is the
    # underline; Q2 has no signal at all and must stay keyless
    # (counted ambiguous because the file marks keys), never
    # bold-keyed from its stem.
    pdf = _born_digital_pdf(tmp_path / "bs.pdf", [
        {"stem_bold": True, "underline": [0]},
        {"stem_bold": True},
    ])
    out = _build(tmp_path, pdf)
    assert out["counts"]["accepted"] == 1
    assert out["questions"][0]["correct_option"] == "A"
    assert out["questions"][0]["answer_source"] == "underlined"
    assert out["counts"]["bold_keys"] == 0
    assert out["counts"]["hidden_key_ambiguous"] == 1


def test_zero_and_two_underlined_stay_keyless(tmp_path):
    pdf = _born_digital_pdf(tmp_path / "amb.pdf", [
        {"underline": [1]},          # the convention is present
        {"underline": [0, 2]},       # two underlined: ambiguous
        {},                          # zero underlined: ambiguous
    ])
    out = _build(tmp_path, pdf)
    assert out["counts"]["accepted"] == 1
    assert out["counts"]["underline_keys"] == 1
    assert out["counts"]["hidden_key_ambiguous"] == 2
    assert out["counts"]["underline_ambiguous"] == 2
    assert out["counts"]["rejected"] == 2


def test_signal_conflict_is_ambiguous(tmp_path):
    pdf = _born_digital_pdf(tmp_path / "conf.pdf", [
        {"underline": [0], "bold": [1]},
    ])
    out = _build(tmp_path, pdf)
    assert out["counts"]["accepted"] == 0
    assert out["counts"]["hidden_keys"] == 0
    assert out["counts"]["hidden_key_ambiguous"] == 1


def test_signals_agreeing_pick_strongest_source(tmp_path):
    pdf = _born_digital_pdf(tmp_path / "agree.pdf", [
        {"underline": [2], "bold": [2],
         "color": {2: (0.0, 0.0, 0.8)}},
    ])
    out = _build(tmp_path, pdf)
    assert out["counts"]["accepted"] == 1
    q = out["questions"][0]
    assert q["correct_option"] == "C"
    assert q["answer_source"] == "underlined"  # underlined > bold
    assert out["counts"]["underline_keys"] == 1
    assert out["counts"]["bold_keys"] == 0
    assert out["counts"]["color_keys"] == 0


def test_printed_key_wins_over_underline(tmp_path):
    pdf = _born_digital_pdf(tmp_path / "pk.pdf", [{"underline": [1]}])
    out = _build(tmp_path, pdf, key_text="1-D")
    assert out["counts"]["accepted"] == 1
    q = out["questions"][0]
    assert q["correct_option"] == "D"      # printed, not underlined B
    assert q["answer_source"] is None
    assert out["counts"]["hidden_keys"] == 0


# ----------------------------------------------------------------------
# scanned-style image PDF, two columns
# ----------------------------------------------------------------------

def _scanned_pdf(tmp_path: Path):
    """Render questions as a page image; return (pdf, ocr_result).

    Column 1: Q1 underline on B, Q2 bold C.
    Column 2: Q3 underline on D (+ a full-column separator rule
    under the question as a distractor), Q4 two underlines.
    The OCR-shaped result carries one block per line with the
    line's bbox in PDF points, in column reading order."""
    from PIL import Image, ImageDraw, ImageFont
    scale = 72.0 / 300.0
    img = Image.new("RGB", (2480, 3508), "white")
    draw = ImageDraw.Draw(img)
    font_dir = Path("/usr/share/fonts/truetype/dejavu")
    regular = ImageFont.truetype(str(font_dir / "DejaVuSans.ttf"), 44)
    bold = ImageFont.truetype(str(font_dir / "DejaVuSans-Bold.ttf"), 44)
    blocks = []

    def line(x, y, text, font=regular, underline=False):
        draw.text((x, y), text, font=font, fill="black")
        box = draw.textbbox((x, y), text, font=font)
        if underline:
            draw.rectangle([box[0], box[3] + 6, box[2], box[3] + 10],
                           fill="black")
        blocks.append({"type": "text", "text": text, "ocr": True,
                       "bbox": [round(v * scale, 1) for v in box]})
        return y + 78

    def question(x, y, n, underline=(), bold_idx=None):
        y = line(x, y, f"{n}. Which one is right?")
        for i, text in enumerate(OPTS):
            y = line(x + 40, y, f"{'ABCD'[i]}) {text}",
                     font=bold if i == bold_idx else regular,
                     underline=i in underline)
        return y + 60

    y = question(150, 200, 1, underline=(1,))
    y = question(150, y, 2, bold_idx=2)
    y = question(1350, 200, 3, underline=(3,))
    # Separator rule across the whole column: wider than any option,
    # must not become an underline key for Q4's first option.
    draw.rectangle([1350, y - 40, 2330, y - 36], fill="black")
    question(1350, y, 4, underline=(0, 2))

    img_path = tmp_path / "scan.png"
    img.save(img_path)
    pdf = tmp_path / "scan.pdf"
    doc = pymupdf.open()
    page = doc.new_page(width=595, height=842)
    page.insert_image(page.rect, filename=str(img_path))
    doc.save(pdf)
    doc.close()
    result = {"filename": "scan.pdf", "images": [],
              "pages": [{"page": 1, "blocks": blocks}]}
    return pdf, result


def test_scanned_two_column_underline_and_bold(tmp_path):
    pdf, result = _scanned_pdf(tmp_path)
    spec = {"mode": "extract", "grade": "g", "subject": "s",
            "chapter": "", "count": 8, "source_pdf_path": str(pdf)}
    out = build_exam_questions(result, spec, None)
    by_stem = {q["question_text"]: q for q in out["questions"]}
    assert out["counts"]["accepted"] == 3, out["counts"]
    answers = [(q["correct_option"], q["answer_source"])
               for q in out["questions"]]
    assert answers == [("B", "underlined"), ("C", "bold"),
                       ("D", "underlined")]
    assert out["counts"]["underline_keys"] == 2
    assert out["counts"]["bold_keys"] == 1
    assert out["counts"]["color_keys"] == 0
    # Q4 (two underlines) stays keyless and counted ambiguous.
    assert out["counts"]["hidden_key_ambiguous"] == 1
    assert out["counts"]["rejected"] == 1

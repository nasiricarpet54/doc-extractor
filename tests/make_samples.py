"""Generate test sample files under tests/samples/.

Persian text in the PDF samples is drawn in visual order (arabic_reshaper +
python-bidi), exactly like naive PDF writers do — so the extractor's
normalization (visual -> logical) is exercised for real. DOCX/EPUB/HTML
samples carry logical Unicode text.

Run:  python tests/make_samples.py
"""

from __future__ import annotations

import base64
import io
import urllib.request
import zipfile
from pathlib import Path

SAMPLES = Path(__file__).resolve().parent / "samples"
FONTS = SAMPLES / "fonts"
SAMPLES.mkdir(parents=True, exist_ok=True)
FONTS.mkdir(parents=True, exist_ok=True)

FA_TITLE = "گزارش مطالعات اجتماعی"
FA_PARA1 = "این یک متن نمونه برای آزمون استخراج است. شهر تهران پایتخت ایران است و آزمون‌های سراسری هر سال برگزار می‌شوند."
FA_PARA2 = "جدول بالا امتیاز دانش‌آموزان را نشان می‌دهد. استخراج دقیق متن فارسی برای بازسازی کتاب ضروری است."
FA_TABLE = [["نام", "شهر", "امتیاز"],
            ["علی", "تهران", "۹۵"],
            ["سارا", "اصفهان", "۸۸"]]
FA_SCAN_LINES = ["مطالعات اجتماعی", "شهر تهران", "آزمون سراسری", "کتاب چهارم دبستان"]


def get_font() -> Path:
    """Fetch Vazirmatn Regular (or fall back to Noto Naskh Arabic)."""
    for name in ("Vazirmatn-Regular.ttf", "NotoNaskhArabic-Regular.ttf"):
        p = FONTS / name
        if p.exists() and p.stat().st_size > 10000:
            return p
    urls = [
        ("https://github.com/rastikerdar/vazirmatn/releases/download/v33.003/vazirmatn-v33.003.zip",
         "fonts/ttf/Vazirmatn-Regular.ttf", "Vazirmatn-Regular.ttf"),
        ("https://github.com/googlefonts/noto-fonts/raw/main/hinted/ttf/NotoNaskhArabic/NotoNaskhArabic-Regular.ttf",
         None, "NotoNaskhArabic-Regular.ttf"),
    ]
    for url, inner, name in urls:
        try:
            with urllib.request.urlopen(url, timeout=60) as resp:
                content = resp.read()
            if inner:
                z = zipfile.ZipFile(io.BytesIO(content))
                data = z.read(inner)
            else:
                data = content
            p = FONTS / name
            p.write_bytes(data)
            print("font:", p, len(data), "bytes")
            return p
        except Exception as exc:  # noqa: BLE001
            print("font download failed:", url, exc)
    raise SystemExit("Could not download a Persian font")


def get_font_naskh() -> Path:
    """Noto Naskh Arabic — tesseract's fas data reads Naskh-style text
    much more accurately than geometric fonts like Vazirmatn."""
    p = FONTS / "NotoNaskhArabic-Regular.ttf"
    if p.exists() and p.stat().st_size > 10000:
        return p
    url = ("https://github.com/googlefonts/noto-fonts/raw/main/hinted/ttf/"
           "NotoNaskhArabic/NotoNaskhArabic-Regular.ttf")
    with urllib.request.urlopen(url, timeout=60) as resp:
        p.write_bytes(resp.read())
    print("font:", p, p.stat().st_size, "bytes")
    return p


def visual(text: str) -> str:
    """Logical Persian -> visual-order string for reportlab/PIL drawing."""
    import arabic_reshaper
    from bidi.algorithm import get_display
    return get_display(arabic_reshaper.reshape(text))


def visual_keep_zwnj(text: str) -> str:
    """Like visual(), but KEEPS the ZWNJ (get_display drops it).

    arabic_reshaper preserves U+200C between its two letters; reversing
    the reshaped string by hand keeps it between the same two letters
    in visual order. Used for the ZWNJ test PDF, which must carry real
    ZWNJ chars (like the real InDesign book does).
    """
    import arabic_reshaper
    return arabic_reshaper.reshape(text)[::-1]


# ---------------------------------------------------------------- new samples

ZWNJ_WORDS = ["می‌شود", "کتاب‌ها", "مغازه‌هایی", "گفت‌وگوی",
              "خانواده‌تان", "می‌کنند"]
ZWNJ_PARA = ("می‌شود کتاب‌ها را خواند. مغازه‌هایی که در شهر هستند "
             "خانواده‌تان را خوشحال می‌کنند و گفت‌وگوی خوبی دارند.")
ZWNJ_SPLIT_PARA = "می شود کتاب ها را خواند و می کنند کار ها را درست."
MATH_LINES = [
    # (fragments, expected) — fragments are drawn as separate text
    # objects on nearly the same baseline (y jittered a few points,
    # like the real textbook), so the extractor must merge them.
    ([("2", 12, 0), ("2", 8, 4), ("*", 12, 0), ("3", 12, 0),
      ("+", 12, 0), ("4", 12, 0)], "۲² × ۳ + ۴"),
    ([("2", 12, 0), ("4", 8, 4), ("*", 12, 0), ("2", 12, 0),
      ("-", 12, 0), ("3", 12, 0)], "۲⁴ × ۲ − ۳"),
    ([("12", 12, 0), ("/", 12, 0), ("3", 12, 0), ("=", 12, 0),
      ("4", 12, 0)], "۱۲÷۳=۴"),
]
DIGITS_FA = "من 2 کتاب در سال 1402 خریدم و 15 صفحه خواندم."
DIGITS_FA_EXPECTED = "من ۲ کتاب در سال ۱۴۰۲ خریدم و ۱۵ صفحه خواندم."
DIGITS_AR = "اشتريت 3 كتب في عام 2024 وقرأت 10 صفحات."
DIGITS_AR_EXPECTED = "اشتریت ۳ کتب فی عام ۲۰۲۴ وقرأت ۱۰ صفحات."
DIGITS_EN = "I bought ۲ books in ۲۰۲۴ and read ۱۵ pages."
DIGITS_EN_EXPECTED = "I bought 2 books in 2024 and read 15 pages."
ALIGN_FA_JUSTIFY = ("این متن برای آزمون تراز نوشته شده است. هر خط این بند باید تمام عرض "
                    "ستون را پر کند تا هم‌تراز شناخته شود. خط آخر معمولا کوتاه‌تر است.")
ORDER_RIGHT_COL = "ستون راست اول است و باید اول خوانده شود."
ORDER_LEFT_COL = "ستون چپ دوم است و باید بعد خوانده شود."
SCAN_PARA_LINES = [
    "این یک آزمون ریاضی است که به صورت اسکن شده آمده است.",
    "در این آزمون دانش‌آموز باید مسئله‌ها را با دقت حل کند.",
    "هر مسئله دو نمره دارد و زمان آزمون شصت دقیقه است.",
]


def make_zwnj_pdf(font_path: Path) -> None:
    """Persian lines with real ZWNJ chars + a space-split line for the
    repair pass."""
    from reportlab.lib.pagesizes import A4
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    from reportlab.pdfgen import canvas

    pdfmetrics.registerFont(TTFont("Vazir", str(font_path)))
    W, H = A4
    out = SAMPLES / "sample_zwnj.pdf"
    c = canvas.Canvas(str(out), pagesize=A4)
    c.setFont("Vazir", 14)
    c.drawRightString(W - 50, H - 70, visual_keep_zwnj(" ".join(ZWNJ_WORDS)))
    c.setFont("Vazir", 12)
    y = H - 120
    for line in wrap_visual_lines(ZWNJ_PARA, "Vazir", 12, W - 100):
        c.drawRightString(W - 50, y, visual_keep_zwnj(line))
        y -= 22
    y -= 10
    # the same words with a plain space instead of ZWNJ: the repair pass
    # must restore them (this is what a ZWNJ-less PDF looks like)
    for line in wrap_visual_lines(ZWNJ_SPLIT_PARA, "Vazir", 12, W - 100):
        c.drawRightString(W - 50, y, visual_keep_zwnj(line))
        y -= 22
    c.showPage()
    c.save()
    print("wrote", out)


def make_math_pdf(font_path: Path) -> None:
    """Math expressions drawn as separate fragments (exponents raised
    and smaller, operators detached), plus a stacked fraction."""
    from reportlab.lib.pagesizes import A4
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    from reportlab.pdfgen import canvas

    pdfmetrics.registerFont(TTFont("Vazir", str(font_path)))
    W, H = A4
    out = SAMPLES / "sample_math.pdf"
    c = canvas.Canvas(str(out), pagesize=A4)
    y = H - 80
    for frags, _expected in MATH_LINES:
        # LTR: draw left-to-right from x=60, y jittered +-2pt so each
        # fragment is its own rawdict line (like the real textbook)
        x = 60
        for i, (txt, size, dy) in enumerate(frags):
            c.setFont("Helvetica", size)
            c.drawString(x, y + dy + (2 if i % 2 else -2), txt)
            x += pdfmetrics.stringWidth(txt, "Helvetica", size) + 4
        y -= 40
    # stacked fraction: 3 over 4, centred on x=120
    c.setFont("Helvetica", 12)
    c.drawCentredString(120, y + 8, "3")
    c.line(100, y + 2, 140, y + 2)
    c.drawCentredString(120, y - 16, "4")
    c.showPage()
    c.save()
    print("wrote", out)


def make_digits_pdf(font_path: Path) -> None:
    """One Persian, one Arabic and one English paragraph, each with
    digits in the 'wrong' script for its language."""
    from reportlab.lib.pagesizes import A4
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    from reportlab.pdfgen import canvas

    pdfmetrics.registerFont(TTFont("Vazir", str(font_path)))
    W, H = A4
    out = SAMPLES / "sample_digits.pdf"
    c = canvas.Canvas(str(out), pagesize=A4)
    c.setFont("Vazir", 12)
    y = H - 70
    for line in wrap_visual_lines(DIGITS_FA, "Vazir", 12, W - 100):
        c.drawRightString(W - 50, y, visual(line))
        y -= 22
    y -= 10
    for line in wrap_visual_lines(DIGITS_AR, "Vazir", 12, W - 100):
        c.drawRightString(W - 50, y, visual(line))
        y -= 22
    y -= 10
    # English with Persian digits: Helvetica has no Persian-digit glyphs
    # (reportlab would mangle them), so draw it with the Persian font
    # left-to-right — the extractor still reads it as a Latin line.
    c.setFont("Vazir", 12)
    c.drawString(50, y, DIGITS_EN)
    c.showPage()
    c.save()
    print("wrote", out)


def make_align_pdf(font_path: Path) -> None:
    """Alignment-override cases: a Persian paragraph drawn left-aligned
    (geometry says left, the rule must override to right/justify) and
    an English paragraph drawn right-aligned (must override to
    left/justify), plus a centered Persian heading and a justified
    Persian paragraph."""
    from reportlab.lib.pagesizes import A4
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    from reportlab.pdfgen import canvas

    pdfmetrics.registerFont(TTFont("Vazir", str(font_path)))
    W, H = A4
    out = SAMPLES / "sample_align.pdf"
    c = canvas.Canvas(str(out), pagesize=A4)
    c.setFont("Vazir", 16)
    c.drawCentredString(W / 2, H - 70, visual_keep_zwnj("عنوان وسط‌چین"))
    # Persian paragraph drawn LEFT-aligned (drawString from the left)
    c.setFont("Vazir", 12)
    y = H - 120
    for line in wrap_visual_lines(ALIGN_FA_JUSTIFY, "Vazir", 12, W - 100):
        c.drawString(50, y, visual(line))
        y -= 22
    y -= 10
    # single short Persian line, drawn left -> must become right
    c.drawString(50, y, visual_keep_zwnj("خط کوتاه فارسی"))
    y -= 30
    # English paragraph drawn RIGHT-aligned
    c.setFont("Helvetica", 12)
    c.drawRightString(W - 50, y, "This English paragraph is drawn right-aligned on purpose.")
    y -= 22
    c.drawRightString(W - 50, y, "The extractor must never leave it right-aligned.")
    y -= 30
    # single short English line, drawn right -> must become left
    c.drawRightString(W - 50, y, "Short English line")
    y -= 30
    # justified Persian paragraph (the normal case)
    c.setFont("Vazir", 12)
    draw_justified_rtl(c, ALIGN_FA_JUSTIFY, "Vazir", 12, W - 50, y, W - 100)
    c.showPage()
    c.save()
    print("wrote", out)


def make_scanned_para_pdf(font_path: Path) -> None:
    """A synthetic scanned Persian page: real paragraphs as an image
    (Naskh font, 300 DPI), a light CamScanner watermark, garbage lines
    ('@ @ @', 'cpl'), plus a second, blank page that yields no text."""
    from PIL import Image, ImageDraw, ImageFont
    from reportlab.lib.pagesizes import A4
    from reportlab.pdfgen import canvas

    font = ImageFont.truetype(str(get_font_naskh()), 64,
                              layout_engine=ImageFont.Layout.BASIC)
    small = ImageFont.truetype(str(get_font_naskh()), 44,
                               layout_engine=ImageFont.Layout.BASIC)
    img = Image.new("RGB", (2480, 3508), "white")
    d = ImageDraw.Draw(img)
    y = 400
    for line in SCAN_PARA_LINES:
        d.text((2360, y), visual(line), font=font, fill="black", anchor="ra")
        y += 180
    # watermark + garbage, like a real CamScanner page
    d.text((2360, 3200), visual("CamScanner"), font=small,
           fill=(200, 200, 200), anchor="ra")
    d.text((120, 3200), "@ @ @ cpl", font=small, fill=(180, 180, 180))
    png_path = SAMPLES / "scan_para_page.png"
    img.save(png_path)
    blank = Image.new("RGB", (2480, 3508), "white")
    blank_path = SAMPLES / "scan_blank_page.png"
    blank.save(blank_path)
    out = SAMPLES / "sample_scanned_para.pdf"
    c = canvas.Canvas(str(out), pagesize=A4)
    c.drawImage(str(png_path), 0, 0, width=A4[0], height=A4[1])
    c.showPage()
    c.drawImage(str(blank_path), 0, 0, width=A4[0], height=A4[1])
    c.showPage()
    c.save()
    print("wrote", out)


def make_order_pdf(font_path: Path) -> None:
    """Two-column RTL page: the right column must read first."""
    from reportlab.lib.pagesizes import A4
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    from reportlab.pdfgen import canvas

    pdfmetrics.registerFont(TTFont("Vazir", str(font_path)))
    W, H = A4
    out = SAMPLES / "sample_order.pdf"
    c = canvas.Canvas(str(out), pagesize=A4)
    c.setFont("Vazir", 12)
    # right column [300, 545], left column [50, 280] — same rows
    y = H - 80
    for line in wrap_visual_lines(ORDER_RIGHT_COL, "Vazir", 12, 245):
        c.drawRightString(545, y, visual(line))
        y -= 22
    y = H - 80
    for line in wrap_visual_lines(ORDER_LEFT_COL, "Vazir", 12, 230):
        c.drawRightString(280, y, visual(line))
        y -= 22
    c.showPage()
    c.save()
    print("wrote", out)


def make_chart_jpeg() -> bytes:
    """A simple bar chart as JPEG bytes (kept for byte-equality checks)."""
    from PIL import Image, ImageDraw
    img = Image.new("RGB", (480, 260), "white")
    d = ImageDraw.Draw(img)
    bars = [("A", 90, "#0e4d3c"), ("B", 150, "#c6a15b"), ("C", 60, "#d98e8e")]
    x = 60
    for _label, h, color in bars:
        d.rectangle([x, 220 - h, x + 70, 220], fill=color)
        x += 120
    d.line([40, 220, 460, 220], fill="black", width=2)
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=90)
    return buf.getvalue()


def wrap_visual_lines(text: str, font_name: str, size: int, max_width: float) -> list[str]:
    """Wrap a logical Persian paragraph into lines that fit the page."""
    from reportlab.pdfbase import pdfmetrics
    words = text.split(" ")
    lines, cur = [], ""
    for w in words:
        trial = (cur + " " + w).strip()
        if pdfmetrics.stringWidth(visual(trial), font_name, size) <= max_width:
            cur = trial
        else:
            if cur:
                lines.append(cur)
            cur = w
    if cur:
        lines.append(cur)
    return lines


STYLE_PARA = ("این متن برای آزمون تشخیص تراز نوشته شده است. هر خط این بند باید تمام عرض "
               "ستون را پر کند تا به عنوان متن هم‌تراز شناخته شود. خط آخر بند معمولا کوتاه‌تر "
               "است و در سمت راست صفحه قرار می‌گیرد و هم‌تراز محسوب نمی‌شود. اگر خطی تمام عرض "
               "ستون را بپوشاند و خط‌های پیش از آن هم همین‌طور باشند، بند هم‌تراز است.")


def draw_justified_rtl(c, text, font_name, size, x_right, y, col_width, leading=22):
    """Draw a Persian paragraph justified to the full column width.

    Lines are built from the logical words and stretched with extra spaces
    so each line except the last spans [x_right - col_width, x_right].
    (The extractor collapses the extra spaces back to single spaces.)
    """
    from reportlab.pdfbase import pdfmetrics
    words = text.split(" ")
    space_w = pdfmetrics.stringWidth(" ", font_name, size)
    lines = []
    cur, cur_w = [], 0.0
    for w in words:
        ww = pdfmetrics.stringWidth(visual(w), font_name, size)
        add = ww if not cur else ww + space_w
        if cur and cur_w + add > col_width:
            lines.append(cur)
            cur, cur_w = [w], ww
        else:
            cur.append(w)
            cur_w += add
    if cur:
        lines.append(cur)
    for i, line_words in enumerate(lines):
        widths = [pdfmetrics.stringWidth(visual(w), font_name, size)
                  for w in line_words]
        n = len(line_words)
        if i < len(lines) - 1 and n > 1:
            line_w = sum(widths) + (n - 1) * space_w
            extra_spaces = max(0, round((col_width - line_w) / space_w))
            base, rem = divmod(extra_spaces, n - 1)
            parts = []
            for j, w in enumerate(line_words):
                parts.append(w)
                if j < n - 1:
                    parts.append(" " * (1 + base + (1 if j < rem else 0)))
            line_text = "".join(parts)
        else:
            line_text = " ".join(line_words)
        c.drawRightString(x_right, y, visual(line_text))
        y -= leading
    return y


def make_style_pdf(font_path: Path) -> None:
    """One left, one centered, one right and one justified line, plus a
    bold line and a colored line — for the style-fidelity tests."""
    from reportlab.lib.pagesizes import A4
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    from reportlab.pdfgen import canvas

    pdfmetrics.registerFont(TTFont("Vazir", str(font_path)))
    W, H = A4
    out = SAMPLES / "sample_style.pdf"
    c = canvas.Canvas(str(out), pagesize=A4)
    # left-aligned English, 12pt
    c.setFont("Helvetica", 12)
    c.drawString(50, H - 70, "Left aligned line")
    # centered English, 14pt (below the heading threshold of 12*1.3).
    # Lines are 40pt apart so they stay separate blocks (the grouping
    # threshold is ~0.9 * font size).
    c.setFont("Helvetica", 14)
    c.drawCentredString(W / 2, H - 110, "Centered line")
    # right-aligned Persian, 12pt
    c.setFont("Vazir", 12)
    c.drawRightString(W - 50, H - 150, visual("خط راست‌چین"))
    # bold English, 12pt
    c.setFont("Helvetica-Bold", 12)
    c.drawString(50, H - 190, "Bold line sample")
    # red English, 12pt
    c.setFillColorRGB(0.8, 0.1, 0.1)
    c.setFont("Helvetica", 12)
    c.drawString(50, H - 230, "Colored line sample")
    c.setFillColorRGB(0, 0, 0)
    # justified Persian paragraph, 12pt, full column [50, W-50]
    c.setFont("Vazir", 12)
    draw_justified_rtl(c, STYLE_PARA, "Vazir", 12, W - 50, H - 290, W - 100)
    c.showPage()
    c.save()
    print("wrote", out)


def make_fa_pdf(font_path: Path, chart_jpeg: bytes) -> None:
    from reportlab.lib.pagesizes import A4
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    from reportlab.pdfgen import canvas

    pdfmetrics.registerFont(TTFont("Vazir", str(font_path)))
    W, H = A4
    out = SAMPLES / "sample_fa.pdf"
    chart_path = SAMPLES / "chart.jpg"
    chart_path.write_bytes(chart_jpeg)
    c = canvas.Canvas(str(out), pagesize=A4)
    # ---- page 1
    c.setFont("Vazir", 20)
    c.drawRightString(W - 50, H - 70, visual(FA_TITLE))
    c.setFont("Vazir", 12)
    y = H - 120
    for para in (FA_PARA1, FA_PARA2):
        for line in wrap_visual_lines(para, "Vazir", 12, W - 100):
            c.drawRightString(W - 50, y, visual(line))
            y -= 22
        y -= 10
    # table: explicit ruling lines + text (layout-detectable)
    x0, x1 = 80, W - 80
    ty = y - 20
    col_w = (x1 - x0) / 3
    row_h = 26
    c.setStrokeColorRGB(0, 0, 0)
    for r in range(4):
        c.line(x0, ty - r * row_h, x1, ty - r * row_h)
    for col in range(4):
        c.line(x0 + col * col_w, ty, x0 + col * col_w, ty - 3 * row_h)
    c.setFont("Vazir", 12)
    for r, row in enumerate(FA_TABLE):
        for col_i, cell in enumerate(row):
            cx = x1 - col_i * col_w - 8
            c.drawRightString(cx, ty - r * row_h - 18, visual(cell))
    c.drawImage(str(chart_path), 80, 120, width=360, height=195)
    c.setFont("Vazir", 10)
    c.drawRightString(W - 50, 90, visual("نمودار امتیازها"))
    c.showPage()
    # ---- page 2 (same image again -> dedupe test)
    c.setFont("Vazir", 14)
    c.drawRightString(W - 50, H - 70, visual("صفحهٔ دوم گزارش"))
    c.setFont("Vazir", 12)
    c.drawRightString(W - 50, H - 110, visual("این صفحه تصویر نمودار را دوباره نشان می‌دهد."))
    c.drawImage(str(chart_path), 80, H - 420, width=360, height=195)
    c.showPage()
    c.save()
    print("wrote", out)


def make_scanned_pdf(font_path: Path) -> None:
    from PIL import Image, ImageDraw, ImageFont
    from reportlab.lib.pagesizes import A4
    from reportlab.pdfgen import canvas

    # Naskh-style font: tesseract fas reads it far more accurately than
    # geometric fonts like Vazirmatn. layout_engine=BASIC is essential:
    # PIL's default raqm engine would re-shape the already-reshaped visual
    # string (double shaping) and mangle the glyphs.
    font = ImageFont.truetype(str(get_font_naskh()), 88,
                              layout_engine=ImageFont.Layout.BASIC)
    # render at 300 DPI (A4) so the OCR render is 1:1, not upscaled blur
    img = Image.new("RGB", (2480, 3508), "white")
    d = ImageDraw.Draw(img)
    y = 400
    for line in FA_SCAN_LINES:
        d.text((2360, y), visual(line), font=font, fill="black", anchor="ra")
        y += 220
    png_path = SAMPLES / "scan_page.png"
    img.save(png_path)
    out = SAMPLES / "sample_scanned.pdf"
    c = canvas.Canvas(str(out), pagesize=A4)
    c.drawImage(str(png_path), 0, 0, width=A4[0], height=A4[1])
    c.showPage()
    c.save()
    print("wrote", out)


def make_en_pdf() -> None:
    from reportlab.lib.pagesizes import A4
    from reportlab.pdfgen import canvas

    W, H = A4
    out = SAMPLES / "sample_en.pdf"
    c = canvas.Canvas(str(out), pagesize=A4)
    c.setFont("Helvetica-Bold", 18)
    c.drawString(50, H - 70, "Extraction Test Report")
    c.setFont("Helvetica", 12)
    c.drawString(50, H - 110, "This is an English sample document for exact text extraction.")
    c.drawString(50, H - 130, "The quick brown fox jumps over the lazy dog.")
    x0, x1 = 50, W - 50
    ty = H - 180
    for r in range(4):
        c.line(x0, ty - r * 24, x1, ty - r * 24)
    for col in range(4):
        c.line(x0 + col * (x1 - x0) / 3, ty, x0 + col * (x1 - x0) / 3, ty - 3 * 24)
    rows = [["Name", "City", "Score"], ["Alice", "Paris", "95"], ["Bob", "Berlin", "88"]]
    for r, row in enumerate(rows):
        for ci, cell in enumerate(row):
            c.drawString(x0 + ci * (x1 - x0) / 3 + 6, ty - r * 24 - 17, cell)
    c.showPage()
    c.save()
    print("wrote", out)


def make_docx(chart_jpeg: bytes) -> None:
    from docx import Document
    from docx.shared import Pt

    doc = Document()
    doc.add_heading(FA_TITLE, level=1)
    doc.add_paragraph(FA_PARA1)
    doc.add_paragraph(FA_PARA2)
    table = doc.add_table(rows=3, cols=3)
    for r, row in enumerate(FA_TABLE):
        for ci, cell in enumerate(row):
            table.rows[r].cells[ci].text = cell
    chart_path = SAMPLES / "chart.jpg"
    doc.add_picture(str(chart_path), width=Pt(360))
    out = SAMPLES / "sample_fa.docx"
    doc.save(str(out))
    print("wrote", out)


def make_epub(chart_jpeg: bytes) -> None:
    from ebooklib import epub

    book = epub.EpubBook()
    book.set_title(FA_TITLE)
    book.set_language("fa")
    book.add_author("Test")
    c1 = epub.EpubHtml(title="فصل اول", file_name="chap1.xhtml", lang="fa")
    c1.content = f"""<html><body>
      <h1>فصل اول: مقدمه</h1>
      <p>{FA_PARA1}</p>
      <table><tr><th>نام</th><th>شهر</th><th>امتیاز</th></tr>
      <tr><td>علی</td><td>تهران</td><td>۹۵</td></tr></table>
      </body></html>"""
    c2 = epub.EpubHtml(title="فصل دوم", file_name="chap2.xhtml", lang="fa")
    c2.content = f"""<html><body>
      <h1>فصل دوم: ادامه</h1>
      <p>{FA_PARA2}</p>
      <p><img src="chart.jpg" alt="نمودار"/></p>
      </body></html>"""
    img = epub.EpubImage()
    img.file_name = "chart.jpg"
    img.media_type = "image/jpeg"
    img.content = chart_jpeg
    book.add_item(img)
    book.add_item(c1)
    book.add_item(c2)
    book.spine = ["nav", c1, c2]
    book.add_item(epub.EpubNcx())
    book.add_item(epub.EpubNav())
    out = SAMPLES / "sample_fa.epub"
    epub.write_epub(str(out), book)
    print("wrote", out)


def make_html(chart_jpeg: bytes) -> None:
    b64 = base64.b64encode(chart_jpeg).decode()
    html_doc = f"""<!DOCTYPE html><html lang="fa" dir="rtl"><head><meta charset="utf-8">
    <title>{FA_TITLE}</title></head><body>
    <h1>{FA_TITLE}</h1>
    <p>{FA_PARA1}</p>
    <table><tr><th>نام</th><th>شهر</th><th>امتیاز</th></tr>
    <tr><td>علی</td><td>تهران</td><td>۹۵</td></tr>
    <tr><td>سارا</td><td>اصفهان</td><td>۸۸</td></tr></table>
    <p>{FA_PARA2}</p>
    <img src="data:image/jpeg;base64,{b64}" alt="نمودار">
    </body></html>"""
    out = SAMPLES / "sample_fa.html"
    out.write_text(html_doc, encoding="utf-8")
    print("wrote", out)


if __name__ == "__main__":
    font = get_font()
    chart = make_chart_jpeg()
    make_fa_pdf(font, chart)
    make_style_pdf(font)
    make_scanned_pdf(font)
    make_en_pdf()
    make_docx(chart)
    make_epub(chart)
    make_html(chart)
    make_zwnj_pdf(font)
    make_math_pdf(font)
    make_digits_pdf(font)
    make_align_pdf(font)
    make_scanned_para_pdf(font)
    make_order_pdf(font)
    print("samples ready in", SAMPLES)

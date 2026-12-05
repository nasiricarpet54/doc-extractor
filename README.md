# Doc Extractor — استخراج‌کنندهٔ سند

[English below](#english)

وب‌اپی برای استخراج **دقیق و کامل** محتوای فایل‌ها — بدون خلاصه‌سازی و بدون بازنویسی —
برای استفادهٔ دوباره در ساخت وب‌سایت، اپ موبایل و برنامه.

## چه چیزی استخراج می‌شود

| ورودی | خروجی |
|---|---|
| PDF (متن‌دار و اسکن‌شده) | متن کامل هر صفحه با مختصات، تیترها، جدول‌ها، تصاویر، OCR صفحات اسکن‌شده |
| Word (.docx) | پاراگراف‌ها، تیترها (از استایل)، جدول‌ها، تصاویر |
| EPUB | فصل‌ها به ترتیب spine، متن، جدول، تصویر |
| HTML | متن به ترتیب سند، جدول، تصویر (base64 هم استخراج می‌شود) |
| TXT / Markdown | متن، تیترها و جدول‌های Markdown |

- **همهٔ زبان‌ها** پشتیبانی می‌شوند؛ فارسی دقیق (متن، جدول و OCR فارسی با Tesseract `fas+eng`).
- **صفحه‌بندی دقیق:** خروجی کاملاً صفحه‌به‌صفحه است — هر بلوک شمارهٔ صفحهٔ خودش را دارد و هیچ‌چیز بین صفحه‌ها ادغام نمی‌شود؛ داده برای بازسازی کتاب کافی است.
- **تصاویر با کیفیت اصلی و کمترین حجم:** تصاویر توکار با بایت‌های اصلی خودشان ذخیره می‌شوند (بدون فشرده‌سازی دوباره، بدون تبدیل JPEG به PNG)؛ تصویر تکراری در چند صفحه فقط یک بار ذخیره و از هر صفحه ارجاع می‌شود؛ ماسک شفافیت (smask)، آبجکت‌های ماسک/استنسیل و خرده‌تصویرهای تزئینی کوچک به‌عنوان تصویر صادر نمی‌شوند؛ فرمت‌های غیرمرورگری (JBIG2 ،JPEG2000) به PNG تبدیل می‌شوند.
- **نرمال‌سازی فارسی:** متن استخراج‌شده به یونیکد منطقی تمیز تبدیل می‌شود (NFKC، فرم‌های نمایشی عربی ← حروف استاندارد، حذف تطویل، ی/ک عربی ← ی/ک فارسی؛ متن‌های ذخیره‌شده به ترتیب نمایشی به ترتیب منطقی برگردانده می‌شوند).
- صفحات PDF بدون لایهٔ متن (اسکن‌شده / عکس) با **OCR در ۳۰۰ DPI** خوانده می‌شوند و بلوک‌ها با `ocr: true` علامت می‌خورند؛ رندر ۳۰۰ DPI صفحه هم به‌صورت JPEG کم‌حجم ذخیره می‌شود.
- نمودارهای برداری (vector) PDF به‌صورت تصویر رندر و استخراج می‌شوند.
- جدول‌ها از چیدمان خطوط و متن تشخیص داده می‌شوند (نه فقط جدول‌های برچسب‌خورده): هندسهٔ جدول با pdfplumber به دست می‌آید و متن هر سلول از کاراکترهای خام PDF بر اساس موقعیت بازسازی می‌شود (ترتیب منطقی راست‌به‌چپ برای جدول‌های فارسی)؛ «جدول‌های» تک‌ستونه (جعبهٔ متن قاب‌دار) حذف می‌شوند.
- خروجی ZIP شامل: `extracted.json` (دادهٔ ساخت‌یافتهٔ کامل)، `full.txt`، `document.md`، **`book.html`** (کل کتاب به‌صورت صفحهٔ وب)، `tables/*.csv`، `images/*`.

## محدودیت‌ها (نسخهٔ ۱)

- حداکثر **۱۰۰ مگابایت** و **۵۰۰ صفحه** برای هر فایل.
- فایل‌ها و نتایج **۲ ساعت** بعد حذف می‌شوند. بدون دیتابیس و بدون احراز هویت (دموی عمومی).
- Word قدیمی (`.doc` باینری) پشتیبانی نمی‌شود — اول آن را به `.docx` تبدیل کنید (Word یا LibreOffice).

## اجرا روی کامپیوتر خودتان

```bash
# پیش‌نیاز: Python 3.12 و Tesseract با داده‌های fas/eng/ara
# Ubuntu/Debian:
sudo apt-get install tesseract-ocr tesseract-ocr-fas tesseract-ocr-eng tesseract-ocr-ara

pip install -r requirements.txt
uvicorn app.main:app --host 0.0.0.0 --port 8000
# باز کنید: http://localhost:8000
```

## API

| متد | مسیر | توضیح |
|---|---|---|
| POST | `/api/extract` | آپلود فایل (multipart `file`) ← `{job_id}` |
| GET | `/api/jobs/{id}` | وضعیت و پیشرفت `{status, progress}` |
| GET | `/api/jobs/{id}/result` | JSON کامل استخراج |
| GET | `/api/jobs/{id}/book.html` | کل کتاب به‌صورت صفحهٔ وب (صفحه‌به‌صفحه، با تصاویر و جدول‌ها) |
| GET | `/api/jobs/{id}/download` | ZIP شامل JSON، TXT، MD، **book.html**، CSV جدول‌ها، تصاویر |
| GET | `/api/jobs/{id}/images/{name}` | یک تصویر استخراج‌شده |

ساختار JSON خروجی:

```json
{
  "filename": "book.pdf", "filetype": "pdf",
  "pages": [{"page": 1, "blocks": [
    {"type": "heading", "level": 1, "text": "..."},
    {"type": "text", "text": "...", "bbox": [x0, y0, x1, y1], "lang": "fa"},
    {"type": "table", "rows": [["a", "b"], ["1", "2"]]},
    {"type": "image", "image_id": "img_001", "bbox": [...], "width": 800, "height": 600}
  ]}],
  "images": [{"id": "img_001", "filename": "img_001.jpg", "page": 1, "width": 800, "height": 600,
              "format": "jpeg", "original": true, "bytes": 12345}],
  "stats": {"pages": 1, "words": 42, "images": 1, "tables": 1}
}
```

صفحهٔ وب کتاب (`book.html`) از همین JSON ساخته می‌شود (یک منبع حقیقت واحد):
هر صفحهٔ کتاب یک بخش جداگانه با نشان شمارهٔ صفحه، متن‌ها به ترتیب خواندن،
تصاویر سر جایشان و جدول‌ها به‌صورت جدول واقعی HTML؛ با فونت وزیرمتن،
دکمه‌های صفحهٔ قبل/بعد، پرش به صفحهٔ N و فهرست ساخته‌شده از تیترها.

## دیپلوی روی Railway (رایگان)

1. در [railway.com](https://railway.com) با GitHub وارد شوید → **New Project** → **Deploy from GitHub repo** → همین ریپو را انتخاب کنید.
2. Railway فایل `Dockerfile` را خودش تشخیص می‌دهد و بیلد می‌کند؛ نیازی به تنظیم دیگری نیست (پورت از متغیر `$PORT` خوانده می‌شود).
3. بعد از دیپلوی، از تب **Settings → Domains** یک دامنهٔ عمومی بگیرید (`*.up.railway.app`).

نکته: پلن رایگان Railway بعد از پایان تریال، سرویس را بعد از چند دقیقه بی‌کاری می‌خواباند؛ اولین درخواست بعد از خواب چند ثانیه طول می‌کشد.

## تست‌ها

```bash
pip install -r requirements-dev.txt
python tests/make_samples.py     # ساخت فایل‌های نمونه (فونت وزیرمتن دانلود می‌شود)
pytest tests/ -v                 # تست استخراج مستقیم + تست API با TestClient + تست کتاب واقعی
```

## لایسنس

MIT

---

<a id="english"></a>
# Doc Extractor (English)

A web app that extracts the **complete, faithful** content of documents — no
summarizing, no rewriting — for reuse in websites, mobile apps and programs.

- **Inputs:** PDF (text + scanned, OCR'd with Tesseract `fas+eng` at 300 DPI),
  DOCX, EPUB, HTML, TXT, Markdown. Persian (Farsi) is a first-class citizen.
- **Outputs:** full text with bounding boxes, headings, tables (also as CSV),
  all images, vector charts rendered to images — as `extracted.json` plus
  `full.txt`, `document.md` and a ZIP bundle.
- **Limits (v1):** 100 MB upload, 500 pages/file. Jobs auto-delete after 2 h.
  No DB, no auth (public demo). Legacy binary `.doc` is out of scope — convert
  to `.docx` first.

Run locally with `uvicorn app.main:app --port 8000`, or deploy on Railway —
it auto-detects the `Dockerfile` (see Persian section above for steps).

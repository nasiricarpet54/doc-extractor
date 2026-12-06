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
| **لینک فایل** (`/api/extract-url`) | لینک مستقیم همان فایل‌ها، یا لینک یک صفحهٔ وب (به‌عنوان HTML) — با همان خروجی‌ها |

- **حفظ سبک و تراز متن:** هر بلوک متن/تیتر یک شیء `style` دارد — اندازهٔ قلم، پررنگ/ایتالیک، رنگ متن، تراز (راست/چپ/وسط/هم‌تراز)، ارتفاع خط و فاصلهٔ قبل/بعد پاراگراف؛ در PDF تراز از هندسهٔ خط نسبت به ستون متن تشخیص داده می‌شود (چسبیدن به لبهٔ راست = راست، حاشیه‌های متقارن = وسط، پرکردن تمام عرض ستون = هم‌تراز) و در DOCX/EPUB/HTML تراز و استایل‌های خودِ منبع حفظ می‌شوند. اگر خط‌های یک بند سبک متفاوتی داشته باشند، بلوک فهرست `lines` با سبک هر خط را هم دارد. **`book.html` این سبک‌ها را اعمال می‌کند** (تراز، اندازهٔ قلم، وزن، رنگ و فاصله‌ها) تا هر صفحهٔ وب آینهٔ صفحهٔ کتاب باشد.
- **استخراج از لینک:** در صفحهٔ اصلی فیلد لینک هست، یا مستقیم `POST /api/extract-url` با JSON `{"url": "..."}` — همان `{job_id}` و همان خروجی‌ها (JSON، ZIP، book.html). فقط `http/https` و پورت‌های ۸۰ و ۴۴۳، حداکثر ۵ هدایت، مهلت ۶۰ ثانیه و ۱۰۰ مگابایت. به‌خاطر عمومی‌بودن سرویس، آدرس‌های داخلی/خصوصی (مثل `127.0.0.1` و شبکه‌های محلی) مسدود می‌شوند و نوع فایل باید از پسوند یا `Content-Type` یکی از انواع پشتیبانی‌شده باشد.

- **همهٔ زبان‌ها** پشتیبانی می‌شوند؛ فارسی دقیق (متن، جدول و OCR فارسی با Tesseract `fas+eng`).
- **صفحه‌بندی دقیق:** خروجی کاملاً صفحه‌به‌صفحه است — هر بلوک شمارهٔ صفحهٔ خودش را دارد و هیچ‌چیز بین صفحه‌ها ادغام نمی‌شود؛ داده برای بازسازی کتاب کافی است.
- **تصاویر با کیفیت اصلی و کمترین حجم:** تصاویر توکار با بایت‌های اصلی خودشان ذخیره می‌شوند (بدون فشرده‌سازی دوباره، بدون تبدیل JPEG به PNG)؛ تصویر تکراری در چند صفحه فقط یک بار ذخیره و از هر صفحه ارجاع می‌شود؛ ماسک شفافیت (smask)، آبجکت‌های ماسک/استنسیل و خرده‌تصویرهای تزئینی کوچک به‌عنوان تصویر صادر نمی‌شوند؛ فرمت‌های غیرمرورگری (JBIG2 ،JPEG2000) به PNG تبدیل می‌شوند.
- **نرمال‌سازی فارسی:** متن استخراج‌شده به یونیکد منطقی تمیز تبدیل می‌شود (NFKC، فرم‌های نمایشی عربی ← حروف استاندارد، حذف تطویل، ی/ک عربی ← ی/ک فارسی؛ متن‌های ذخیره‌شده به ترتیب نمایشی به ترتیب منطقی برگردانده می‌شوند).
- صفحات PDF بدون لایهٔ متن (اسکن‌شده / عکس) با **OCR در ۳۰۰ DPI** خوانده می‌شوند و بلوک‌ها با `ocr: true` علامت می‌خورند؛ رندر ۳۰۰ DPI صفحه هم به‌صورت JPEG کم‌حجم ذخیره می‌شود.
- نمودارهای برداری (vector) PDF به‌صورت تصویر رندر و استخراج می‌شوند.
- جدول‌ها از چیدمان خطوط و متن تشخیص داده می‌شوند (نه فقط جدول‌های برچسب‌خورده): هندسهٔ جدول با pdfplumber به دست می‌آید و متن هر سلول از کاراکترهای خام PDF بر اساس موقعیت بازسازی می‌شود (ترتیب منطقی راست‌به‌چپ برای جدول‌های فارسی)؛ «جدول‌های» تک‌ستونه (جعبهٔ متن قاب‌دار) حذف می‌شوند.
- خروجی ZIP شامل: `extracted.json` (دادهٔ ساخت‌یافتهٔ کامل)، `full.txt`، `document.md`، **`book.html`** (کل کتاب به‌صورت صفحهٔ وب)، **`document.docx`** (سند Word)، `tables/*.csv`، `images/*`.
- **خروجی Word (.docx):** دکمهٔ «دانلود ورد» در صفحهٔ نتیجه و مسیر `GET /api/jobs/{id}/document.docx` — سند Word با همان پاراگراف‌ها و سبک‌ها (اندازهٔ قلم، پررنگ/ایتالیک، رنگ، تراز و راست‌به‌چپ بودن پاراگراف‌های فارسی)، تصاویر سر جایشان با کیفیت اصلی و جدول‌های واقعی Word. تراز هر پاراگراف به زبان آن بستگی دارد: فارسی/عربی هم‌تراز یا راست، لاتین هم‌تراز یا چپ.

## محدودیت‌ها (نسخهٔ ۱)

- حداکثر **۱۰۰ مگابایت** و **۲۰۰۰ صفحه** برای هر فایل.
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
| POST | `/api/extract` | آپلود فایل (multipart `file`) ← `{job_id}` — پارامترهای اختیاری: `interactive` (پیش‌فرض روشن)، `ai_provider`، `ai_custom_base_url` / `ai_custom_api_key` / `ai_custom_model` (فقط برای همان استخراج، ذخیره نمی‌شود)، `translate` (پیش‌فرض خاموش)، `translate_lang` (`fa`/`en`/`ar`) |
| POST | `/api/extract-url` | لینک فایل (JSON `{"url": "..."}`) ← `{job_id}` — همان خروجی‌ها و همان جریان کار؛ پارامترهای `interactive` / `ai_provider` / `translate` / `translate_lang` هم در JSON می‌آیند |
| GET | `/api/ai-providers` | هوش‌های مصنوعی تنظیم‌شده روی سرور (`id` + `label`، بدون کلید) و پیش‌فرض؛ «custom» همیشه پیشنهاد می‌شود |
| GET | `/api/jobs/{id}` | وضعیت و پیشرفت `{status, progress}` — وقتی کتاب تعاملی ساخته شود، `ai: {concepts, chapters, provider}` و `translation: {available, lang}` هم دارد |
| GET | `/api/jobs/{id}/result` | JSON کامل استخراج |
| GET | `/api/jobs/{id}/book.html` | کل کتاب به‌صورت صفحهٔ وب (صفحه‌به‌صفحه، با تصاویر و جدول‌ها) |
| GET | `/api/jobs/{id}/document.docx` | سند Word (.docx) — پاراگراف‌ها با سبک و تراز، تصاویر، جدول‌های واقعی |
| GET | `/api/jobs/{id}/full.txt` | متن کامل به‌صورت فایل متنی |
| GET | `/api/jobs/{id}/translated.txt` | متن کامل ترجمه‌شده — فقط وقتی ترجمه روشن بوده و ساخته شده باشد |
| GET | `/api/jobs/{id}/download` | ZIP شامل JSON، TXT، MD، **book.html**، **document.docx**، CSV جدول‌ها، تصاویر (و `translated.txt` وقتی ترجمه شده باشد) |
| GET | `/api/jobs/{id}/images/{name}` | یک تصویر استخراج‌شده |

ساختار JSON خروجی:

```json
{
  "filename": "book.pdf", "filetype": "pdf",
  "pages": [{"page": 1, "blocks": [
    {"type": "heading", "level": 1, "text": "..."},
    {"type": "text", "text": "...", "bbox": [x0, y0, x1, y1], "lang": "fa",
     "style": {"font_size": 12.0, "bold": false, "italic": false, "color": null,
               "align": "justify", "line_height": 1.8, "space_before": 6.0, "space_after": 6.0}},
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
**سبک هر بلوک هم اعمال می‌شود** — تراز، اندازهٔ قلم (مقیاس‌شده)، پررنگ/ایتالیک،
رنگ و فاصله‌ها — تا صفحهٔ وب تا جای ممکن شبیه صفحهٔ اصلی کتاب باشد.

## کتاب تعاملی و هوش مصنوعی

وقتی روی سرور کلید هوش مصنوعی تنظیم شده باشد، `book.html` به‌صورت تعاملی
ساخته می‌شود — **بدون هیچ تغییری در متن اصلی کتاب**:

- **مفاهیم:** برای هر فصل حداکثر ۱۲ مفهوم، با یک فراخوانی به‌ازای هر فصل،
  با توضیح ساده (حداکثر ۳ جمله + دقیقاً ۱ مثال از زندگی روزمره) که فقط
  از روی متن همان فصل نوشته شده؛ سرور چک می‌کند اصطلاح عیناً در متن فصل
  باشد. در صفحهٔ کتاب، واژه‌ها طلایی می‌شوند؛ با زدن روی هر واژه، پنجره‌ای
  (دسکتاپ) یا برگه‌ای از پایین (موبایل) باز می‌شود با توضیح، «مثال از
  زندگی»، لینک «در کتاب، صفحهٔ X» و حداکثر ۲ مفهوم مرتبط — با برچسب
  «توضیح کمکی با هوش مصنوعی».
- **فهرست فصل‌ها** (بازشونده، با درس‌های هر فصل)، **فهرست مفاهیم**، دکمه‌های
  «درس قبل/بعد» و لینک عمیق `#concept-…` برای هر مفهوم.
- **ترجمه (اختیاری، به‌ازای هر فایل):** متن کامل به فارسی (پیش‌فرض)،
  انگلیسی یا عربی ترجمه می‌شود؛ در `book.html` دکمهٔ «ترجمه» نمای متن اصلی
  و ترجمه را جابه‌جا می‌کند و فایل `translated.txt` هم در ZIP می‌آید.
  متن اصلی همیشه دست‌نخورده می‌ماند.

**قانون طلایی:** اگر کلیدی تنظیم نشده باشد یا ساخت مفاهیم/ترجمه به هر دلیلی
ناموفق باشد، خروجی **بایت‌به‌بایت همان `book.html` سادهٔ همیشگی** است و
استخراج هیچ‌وقت به‌خاطر هوش مصنوعی ناموفق نمی‌شود. در پنل وب، گزینهٔ کتاب
تعاملی پیش‌فرض روشن است (وقتی کلیدی نیست، خاموش می‌شود) و ترجمه پیش‌فرض
خاموش.

**هوش‌های مصنوعی (پیش‌فرض: Gemini، بعد OpenAI و DeepSeek):** کلیدها فقط از
متغیرهای محیطی سرور خوانده می‌شوند و هرگز ذخیره نمی‌شوند:

| متغیر محیطی | توضیح |
|---|---|
| `GEMINI_API_KEY` | کلید Gemini (مسیر بومی `generateContent`) |
| `OPENAI_API_KEY` | کلید OpenAI (مدل پیش‌فرض `gpt-4o-mini`) |
| `DEEPSEEK_API_KEY` | کلید DeepSeek (مدل پیش‌فرض `deepseek-chat`) |
| `CUSTOM_AI_BASE_URL` + `CUSTOM_AI_API_KEY` + `CUSTOM_AI_MODEL` | هوش سفارشی سازگار با OpenAI (آدرس پایه + کلید + نام مدل) |

در پنل وب، برای هر فایل می‌شود هوش را انتخاب کرد و برای «سفارشی»، آدرس پایه
+ کلید + نام مدل را داد — آن کلید فقط برای همان استخراج در حافظه استفاده
می‌شود و در `job.json`، دیسک یا لاگ نوشته نمی‌شود. در ربات تلگرام، دستور
`/ai` فقط بین هوش‌های تنظیم‌شده روی سرور انتخاب می‌کند و **ربات هرگز کلید
نمی‌خواهد** (کلید در تاریخچهٔ چت می‌ماند)؛ دستور `/translate` ترجمه را
روشن/خاموش و زبانش را انتخاب می‌کند.

## دیپلوی روی Railway (رایگان)

1. در [railway.com](https://railway.com) با GitHub وارد شوید → **New Project** → **Deploy from GitHub repo** → همین ریپو را انتخاب کنید.
2. Railway فایل `Dockerfile` را خودش تشخیص می‌دهد و بیلد می‌کند؛ نیازی به تنظیم دیگری نیست (پورت از متغیر `$PORT` خوانده می‌شود).
3. بعد از دیپلوی، از تب **Settings → Domains** یک دامنهٔ عمومی بگیرید (`*.up.railway.app`).

نکته: پلن رایگان Railway بعد از پایان تریال، سرویس را بعد از چند دقیقه بی‌کاری می‌خواباند؛ اولین درخواست بعد از خواب چند ثانیه طول می‌کشد.

## ربات تلگرام

همان امکانات پنل وب، در تلگرام — ربات فقط یک کلاینت روی همین API است و منطق استخراج را تکرار نمی‌کند.

**ساخت ربات:**
1. در تلگرام به [@BotFather](https://t.me/BotFather) برو → `/newbot` → یک نام و یوزرنیم بده → **توکن** را بگیر (توکن را هیچ‌وقت در ریپو یا چت نگذار).
2. در Railway یک **سرویس دوم از همین ریپو** بساز (همان پروژه، New Service → Deploy from GitHub repo) و Start Command را بگذار: `python -m app.bot` (دستور پیش‌فرض Dockerfile که وب‌اپ را بالا می‌آورد، جایگزین می‌شود).
3. در همان سرویس، Variables را بگذار:
   - `TELEGRAM_BOT_TOKEN` = توکن ربات
   - `DOC_EXTRACTOR_URL` = آدرس عمومی سرویس وب (مثلاً `https://doc-extractor-production-XXXX.up.railway.app`) — اگر خالی بماند، همان آدرس پیش‌فرض استفاده می‌شود.
4. دیپلوی کن؛ ربات با `/start` جواب می‌دهد.

**کار با ربات:** فایل را بفرست (PDF ،DOCX ،EPUB ،HTML ،TXT ،MD) یا لینک مستقیم فایل را بفرست. ربات پیشرفت را نشان می‌دهد («در حال استخراج… ۴۰٪») و بعد خلاصهٔ فارسی (صفحه، کلمه، تصویر، جدول) + فایل‌ها را می‌فرستد: `full.txt` ،`document.md` ،`book.html` ،`extracted.json`، فایل Word (اگر سرور آن را بدهد) و ZIP کامل؛ دکمه‌های زیر خلاصه هم دانلود دوباره را می‌دهند. با دستور `/ai` هوش مصنوعی کتاب تعاملی را از بین هوش‌های تنظیم‌شده روی سرور انتخاب کن (ربات هرگز کلید نمی‌خواهد) و با `/translate` ترجمهٔ متن را روشن/خاموش و زبانش را انتخاب کن؛ وقتی ترجمه روشن باشد، فایل `translated.txt` هم جداگانه می‌آید.

**محدودیت‌های تلگرام (محدودیت Bot API، نه این ربات):**
- **دریافت فایل فقط تا ۲۰ مگابایت** — فایل بزرگ‌تر را تلگرام به ربات نمی‌رساند؛ برای آن‌ها لینک دانلود فایل را بفرست (API تا ۱۰۰ مگابایت قبول می‌کند).
- **ارسال فایل فقط تا ۵۰ مگابایت** — خروجی بزرگ‌تر از تلگرام فرستاده نمی‌شود و ربات به‌جایش لینک دانلود وب را می‌دهد.

اجرا روی کامپیوتر خودتان: `TELEGRAM_BOT_TOKEN=... python -m app.bot`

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
  DOCX, EPUB, HTML, TXT, Markdown — or a **link** to one of those
  (`POST /api/extract-url`, `{"url": "..."}`, same outputs; http/https only,
  ports 80/443, max 5 redirects, 60 s / 100 MB; private/loopback addresses
  are blocked as an SSRF guard). Persian (Farsi) is a first-class citizen.
- **Outputs:** full text with bounding boxes, headings, tables (also as CSV),
  all images, vector charts rendered to images — as `extracted.json` plus
  `full.txt`, `document.md`, `book.html` and a **Word document
  (`document.docx`, `GET /api/jobs/{id}/document.docx`)** with the same
  paragraphs and styles (font size, bold/italic, color, alignment and RTL
  direction for Persian paragraphs), images inline at original quality and
  real Word tables — and a ZIP bundle. Every text block also carries a
  `style` object (font size, bold/italic, color, alignment right/left/center/
  justify, line height, space before/after); PDF alignment is detected from
  line geometry against the text column, DOCX/EPUB/HTML keep the source's
  native styles, and `book.html` applies them so each rendered page mirrors
  the original.
- **Limits (v1):** 100 MB upload, 2000 pages/file. Jobs auto-delete after 2 h.
  No DB, no auth (public demo). Legacy binary `.doc` is out of scope — convert
  to `.docx` first.

Run locally with `uvicorn app.main:app --port 8000`, or deploy on Railway —
it auto-detects the `Dockerfile` (see Persian section above for steps).

## Telegram bot

The same features as the web panel, on Telegram — the bot is only a client
over the same API and never duplicates extraction logic.

**Setup:**
1. Talk to [@BotFather](https://t.me/BotFather) → `/newbot` → get the
   **token** (never put the token in the repo or in chat).
2. In Railway, create a **second service from the same repo** (same project,
   New Service → Deploy from GitHub repo) and set its Start Command to
   `python -m app.bot` (it replaces the Dockerfile's default web command).
3. In that service, set Variables:
   - `TELEGRAM_BOT_TOKEN` = the bot token
   - `DOC_EXTRACTOR_URL` = the public URL of the web service (e.g.
     `https://doc-extractor-production-XXXX.up.railway.app`) — optional,
     defaults to the live Railway app.
4. Deploy; the bot answers `/start`.

**Use:** send a file (PDF, DOCX, EPUB, HTML, TXT, MD) or paste a direct file
link. The bot shows live progress, then a Persian summary (pages, words,
images, tables) and sends the outputs as documents: `full.txt`,
`document.md`, `book.html`, `extracted.json`, the Word file (when the server
provides it) and the full ZIP; inline buttons under the summary re-download
them.

**Telegram limits (Bot API limits, not this bot's):**
- **Receiving a file caps at 20 MB** — Telegram will not deliver a bigger
  file to the bot; send a download link instead (the API accepts up to
  100 MB).
- **Sending a file caps at 50 MB** — bigger outputs are not sent via
  Telegram; the bot gives the web download link instead.

Run locally with `TELEGRAM_BOT_TOKEN=... python -m app.bot`

"""Extraction tests: Persian exactness, normalization, OCR, pagination,
original-bytes images + dedupe, tables, DOCX/EPUB/HTML, API + ZIP + book.html.

Samples are built by tests/make_samples.py (run it first).
"""

from __future__ import annotations

import io
import json
import time
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.extract import extract_file
from app.extract.common import fix_visual_lines, normalize_persian_text
from app.main import app
from app.render_book import render_book_html
from tests.make_samples import (FA_PARA1, FA_PARA2, FA_SCAN_LINES, FA_TABLE,
                                FA_TITLE, SAMPLES)

CHART_JPEG = SAMPLES / "chart.jpg"


def all_text(result: dict) -> str:
    parts = []
    for page in result["pages"]:
        for b in page["blocks"]:
            if "text" in b:
                parts.append(b["text"])
            if b.get("type") == "table":
                for row in b["rows"]:
                    parts.extend(row)
    return "\n".join(parts)


def tables_of(result: dict) -> list[list[list[str]]]:
    return [b["rows"] for p in result["pages"] for b in p["blocks"]
            if b.get("type") == "table"]


# ---------------------------------------------------------------- normalization

def test_normalize_presentation_forms():
    import arabic_reshaper
    from bidi.algorithm import get_display
    for logical in ("سلام دنیا", "گزارش مطالعات اجتماعی",
                    "بسم الله الرحمن الرحیم", "امتیاز علی ۹۵ است",
                    "تهران ۱۴۰۴"):
        visual = get_display(arabic_reshaper.reshape(logical))
        assert visual != logical  # sanity: reshaped text really differs
        assert fix_visual_lines(visual) == logical
    # ZWNJ: get_display drops it when building the visual string, so the
    # round-trip cannot preserve it — but logical text keeps it intact.
    assert normalize_persian_text("می‌شود") == "می‌شود"


def test_normalize_tatweel_and_yeh_kaf():
    assert normalize_persian_text("ســلام") == "سلام"
    assert normalize_persian_text("كتاب ي") == "کتاب ی"
    # tatweel stripped; shadda (a real diacritic) is kept
    assert normalize_persian_text("الـلّه") == "اللّه"


def test_normalize_plain_logical_unchanged():
    s = "مطالعات اجتماعی چهارم دبستان"
    assert normalize_persian_text(s) == s


# ---------------------------------------------------------------- Persian PDF

def squash_ws(text: str) -> str:
    """Collapse all whitespace — line breaks are layout artifacts."""
    return " ".join(text.split())


def test_fa_pdf_exact(tmp_path):
    result = extract_file(SAMPLES / "sample_fa.pdf", tmp_path)
    assert result["stats"]["pages"] == 2
    text = squash_ws(all_text(result))
    # exact original logical strings must be recoverable. Note: the sample
    # PDF is drawn with arabic_reshaper+python-bidi, and get_display drops
    # ZWNJ when building the visual string — so the PDF itself has no ZWNJ;
    # compare against the ZWNJ-stripped originals for this sample.
    for s in (FA_TITLE, FA_PARA1, FA_PARA2):
        assert squash_ws(s.replace("\u200c", "")) in text, f"missing: {s}"
    # strict pagination: blocks nested per page, page field set
    assert [p["page"] for p in result["pages"]] == [1, 2]
    for p in result["pages"]:
        for b in p["blocks"]:
            assert b["page"] == p["page"]
    # table with exact cells
    tabs = tables_of(result)
    assert len(tabs) >= 1
    flat = [c for rows in tabs for r in rows for c in r]
    for cell in ("علی", "تهران", "۹۵", "سارا", "اصفهان"):
        assert cell in flat, f"table cell missing: {cell}"
    # images: same JPEG on 2 pages -> saved ONCE, original bytes
    assert len(result["images"]) == 1, result["images"]
    im = result["images"][0]
    assert im["format"] == "jpeg" and im["original"] is True
    assert (tmp_path / "images" / im["filename"]).read_bytes() == CHART_JPEG.read_bytes()
    # referenced from both pages
    refs = [b["image_id"] for p in result["pages"] for b in p["blocks"]
            if b.get("type") == "image"]
    assert refs.count(im["id"]) == 2
    assert sorted(im["pages"]) == [1, 2]


def test_scanned_pdf_ocr(tmp_path):
    result = extract_file(SAMPLES / "sample_scanned.pdf", tmp_path)
    text = all_text(result)
    ocr_blocks = [b for p in result["pages"] for b in p["blocks"] if b.get("ocr")]
    assert ocr_blocks, "no OCR blocks produced"
    found = [w for w in ("تهران", "آزمون", "مطالعات") if w in text]
    assert len(found) >= 2, f"OCR recovered too little: {text!r}"
    # the 300-DPI render is saved as an efficient JPEG
    renders = [im for im in result["images"] if im.get("source") == "ocr-render"]
    assert renders and renders[0]["format"] == "jpeg"


def test_en_pdf_exact(tmp_path):
    result = extract_file(SAMPLES / "sample_en.pdf", tmp_path)
    text = all_text(result)
    assert "Extraction Test Report" in text
    assert "The quick brown fox jumps over the lazy dog." in text
    tabs = tables_of(result)
    assert tabs and ["Alice", "Paris", "95"] in tabs[0]


# ---------------------------------------------------------------- other formats

def test_docx(tmp_path):
    result = extract_file(SAMPLES / "sample_fa.docx", tmp_path)
    text = all_text(result)
    for s in (FA_TITLE, FA_PARA1, FA_PARA2):
        assert s in text
    tabs = tables_of(result)
    assert tabs and tabs[0][1] == ["علی", "تهران", "۹۵"]
    assert len(result["images"]) == 1
    assert result["images"][0]["format"] in ("jpeg", "jpg")


def test_epub(tmp_path):
    result = extract_file(SAMPLES / "sample_fa.epub", tmp_path)
    assert result["stats"]["pages"] == 2  # one page per chapter
    text = all_text(result)
    assert FA_PARA1 in text and FA_PARA2 in text
    assert tables_of(result)
    assert len(result["images"]) == 1


def test_html(tmp_path):
    result = extract_file(SAMPLES / "sample_fa.html", tmp_path)
    text = all_text(result)
    assert FA_TITLE in text and FA_PARA1 in text
    assert tables_of(result)
    assert len(result["images"]) == 1  # base64 image extracted


# ---------------------------------------------------------------- book.html

def test_book_html(tmp_path):
    result = extract_file(SAMPLES / "sample_fa.pdf", tmp_path)
    html_doc = render_book_html(result)
    assert html_doc.count('<section class="page"') == 2
    assert "صفحهٔ 1" in html_doc and "صفحهٔ 2" in html_doc
    assert FA_TITLE in html_doc
    assert 'src="images/' in html_doc
    assert "فهرست" in html_doc  # TOC present


# ---------------------------------------------------------------- API end-to-end

@pytest.fixture(scope="module")
def client():
    return TestClient(app)


def _upload_and_wait(client, path: Path, timeout=120):
    with open(path, "rb") as fh:
        r = client.post("/api/extract", files={"file": (path.name, fh)})
    assert r.status_code == 200, r.text
    job_id = r.json()["job_id"]
    deadline = time.time() + timeout
    while time.time() < deadline:
        s = client.get(f"/api/jobs/{job_id}").json()
        if s["status"] == "done":
            return job_id
        if s["status"] == "error":
            raise AssertionError(f"job failed: {s}")
        time.sleep(0.5)
    raise AssertionError("job timed out")


def test_api_e2e_zip_and_book(client, tmp_path):
    job_id = _upload_and_wait(client, SAMPLES / "sample_fa.pdf")
    r = client.get(f"/api/jobs/{job_id}/result")
    assert r.status_code == 200
    result = r.json()
    assert result["stats"]["pages"] == 2
    for p in result["pages"]:
        for b in p["blocks"]:
            assert b["page"] == p["page"]

    zr = client.get(f"/api/jobs/{job_id}/download")
    assert zr.status_code == 200
    zf = zipfile.ZipFile(io.BytesIO(zr.content))
    names = zf.namelist()
    for needed in ("extracted.json", "full.txt", "document.md", "book.html"):
        assert needed in names, names
    assert any(n.startswith("images/") for n in names)
    assert any(n.startswith("tables/") for n in names)
    data = json.loads(zf.read("extracted.json"))
    assert FA_TITLE in all_text(data)

    b = client.get(f"/api/jobs/{job_id}/book.html")
    assert b.status_code == 200
    assert b.text.count('<section class="page"') == 2
    assert FA_TITLE in b.text


def test_api_rejects_unsupported(client):
    r = client.post("/api/extract", files={"file": ("x.doc", b"junk")})
    assert r.status_code == 400

"""Tests for the exam-database save path (per-chapter splitting + bundle).

Covers: TOC parsing, digit-reversal candidates, anchor-based page
offsets, chapter splitting (TOC + فصل fallback), the bundle writer,
the web API toggle (OFF default, ON validation + endpoints), and the
real G04 acceptance book (22 درس, 6 فصول).
"""

from __future__ import annotations

import io
import json
import time
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from reportlab.lib.pagesizes import A4
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen import canvas

import app.main as main_mod
from app.exam_bundle import (
    ExamBundleError,
    _digit_candidates,
    assign_start_pages,
    build_exam_bundle,
    chapter_kind_token,
    find_body_anchors,
    parse_toc_chapters,
    parse_toc_lessons,
    split_into_chapters,
)
from app.main import app
from tests.make_samples import SAMPLES, get_font, visual

G04 = Path.home() / "workspace" / "user" / "files" / (
    "G04_Ejtemai4_____________________.pdf_0_wtxe.pdf")
G04_RESULT = Path.home() / "workspace" / "doc-extractor-qc" / "result5.json"


# --------------------------------------------------------------------------
# synthetic extractor result (a 9-page book with a 3-lesson TOC)
# --------------------------------------------------------------------------

def _tb(text: str, kind: str = "text") -> dict:
    return {"type": kind, "text": text}


def _page(n: int, blocks, images=None) -> dict:
    return {"page": n, "blocks": blocks, "images": images or []}


def _synthetic_result() -> dict:
    """TOC on p2 (3 درس, فصلs الفبا/عددها), body anchors on pp 3/5/7."""
    return {
        "filename": "sample.pdf",
        "stats": {"pages": 9, "words": 40, "images": 3, "tables": 0},
        "images": [
            {"id": "img_001", "filename": "img_001.jpg", "page": 1,
             "source": "image", "width": 100, "height": 100},
            {"id": "img_002", "filename": "img_002.jpg", "page": 3,
             "source": "image", "width": 100, "height": 100},
            {"id": "img_003", "filename": "img_003.png", "page": 5,
             "source": "vector", "width": 100, "height": 100},
        ],
        "pages": [
            _page(1, [_tb("کتاب نمونه")]),
            _page(2, [
                _tb("فهرست", "heading"),
                _tb("فصل اول: الفبا", "heading"),
                _tb("درس اول: آشنایی با الفبا ۳\nدرس دوم: حرف‌های تازه ۵"),
                _tb("فصل دوم: عددها", "heading"),
                _tb("درس سوم: شمارش ۷"),
            ]),
            _page(3, [_tb("آشنایی با الفبا", "heading"),
                      _tb("متن درس اول است."),
                      {"type": "text", "text": "شکل ۱",
                       "overlay_on": "img_002"}]),
            _page(4, [_tb("ادامهٔ درس اول.")]),
            _page(5, [_tb("حرف‌های تازه", "heading"),
                      _tb("متن درس دوم است.")]),
            _page(6, [_tb("ادامهٔ درس دوم.")]),
            _page(7, [_tb("شمارش", "heading"),
                      _tb("متن درس سوم است.")]),
            _page(8, [_tb("ادامهٔ درس سوم.")]),
            _page(9, [_tb("پایان کتاب.")]),
        ],
    }


def _fake_job_dir(tmp_path: Path, result: dict) -> Path:
    """A job dir with the image files a result references."""
    job_dir = tmp_path / "job"
    (job_dir / "images").mkdir(parents=True)
    for img in result.get("images", []):
        (job_dir / "images" / img["filename"]).write_bytes(b"\x89PNG" + b"0" * 10)
    return job_dir


# --------------------------------------------------------------------------
# unit: TOC parsing
# --------------------------------------------------------------------------

def test_chapter_kind_token_kinds_and_ordinals():
    assert chapter_kind_token("فصل اول: بهداشت") == (
        "فصل", "اول", "اول", "بهداشت")
    assert chapter_kind_token("درس ۳") == ("درس", "3", "۳", "")
    assert chapter_kind_token("بخش دوم") == ("بخش", "دوم", "دوم", "")
    assert chapter_kind_token("فصل‌های کتاب") is None
    assert chapter_kind_token("درس‌هایی از زندگی") is None
    assert chapter_kind_token("فصل") is None


def test_parse_toc_chapters_finds_fasl_lines():
    result = {"pages": [
        _page(1, [_tb("فهرست مطالب", "heading"),
                  _tb("فصل اول: بهداشت فردی ..... ۵"),
                  _tb("فصل دوم: پوست ..... ۱۲")]),
        _page(2, [_tb("بهداشت فردی", "heading")]),
    ]}
    chapters, toc_pages = parse_toc_chapters(result)
    assert len(chapters) == 2
    assert chapters[0]["kind"] == "فصل" and chapters[0]["token"] == "اول"
    assert chapters[0]["title"] == "بهداشت فردی"
    assert chapters[0]["digit_str"] == "۵"
    assert chapters[1]["digit_str"] == "۱۲"
    assert toc_pages == {1}
    # a درس line is not a chapter line (and a page with no chapter
    # lines is not recorded as a TOC page)
    assert parse_toc_chapters({"pages": [
        _page(1, [_tb("فهرست", "heading"),
                  _tb("درس اول: همسایه ما ..... ۵")]),
    ]}) == ([], set())


def test_parse_toc_lessons_fehrest_mataleb_title():
    """«فهرست مطالب» (not just «فهرست») opens the contents list."""
    result = {"pages": [
        _page(1, [_tb("فهرست مطالب", "heading"),
                  _tb("درس اول: همسایه ما ..... ۵"),
                  _tb("درس دوم: شهر من ..... ۱۲")]),
        _page(2, [_tb("همسایه ما", "heading")]),
    ]}
    lessons, toc_pages = parse_toc_lessons(result)
    assert len(lessons) == 2
    assert toc_pages == {1}


def test_toc_parsing_finds_three_lessons_with_fasl():
    lessons, toc_pages = parse_toc_lessons(_synthetic_result())
    assert [(l["ordinal"], l["title"], l["fasl"], l["digit_str"])
            for l in lessons] == [
        ("اول:", "آشنایی با الفبا", "فصل اول: الفبا", "۳"),
        ("دوم:", "حرف‌های تازه", "فصل اول: الفبا", "۵"),
        ("سوم:", "شمارش", "فصل دوم: عددها", "۷"),
    ]
    assert toc_pages == {2}


def test_toc_parsing_skips_cover_and_body_pages():
    # a result with no «فهرست» heading -> no lessons
    result = _synthetic_result()
    result["pages"][1]["blocks"] = [_tb("مقدمه"), _tb("درس اول: چیزی ۳")]
    lessons, toc_pages = parse_toc_lessons(result)
    assert lessons == [] and toc_pages == set()


def test_digit_candidates_handles_reversed_digits():
    # InDesign flips digit order on some TOC lines: «۵۱» may mean 15.
    assert _digit_candidates("۵۱") == {51, 15}
    assert _digit_candidates("۵") == {5}
    assert _digit_candidates("۰۰۱") == {1, 100}
    assert _digit_candidates("۱۲") == {12, 21}


def test_assign_start_pages_uses_anchor_offset_mode():
    # G04-like: printed numbers are 8 less than PDF pages (TOC «۵۱» -> 15
    # is a reversed read of printed 15? no: anchors vote the offset).
    lessons = [
        {"ordinal": 1, "title": "a", "fasl": "x", "digit_str": "۵۱"},
        {"ordinal": 2, "title": "b", "fasl": "x", "digit_str": "۳۴"},
        {"ordinal": 3, "title": "c", "fasl": "y", "digit_str": "۹۷"},
    ]
    anchors = {0: 23, 1: 42, 2: 87}  # PDF pages of the lesson headings
    starts, offset = assign_start_pages(lessons, anchors, 120)
    # digit candidates: 51/15, 34/43, 97/79; only offset +8 fits all
    # (15+8=23, 34+8=42, 79+8=87)
    assert starts == [23, 42, 87]
    assert offset == 8


def test_assign_start_pages_strictly_increasing():
    lessons = [
        {"ordinal": 1, "title": "a", "fasl": "x", "digit_str": "۵"},
        {"ordinal": 2, "title": "b", "fasl": "x", "digit_str": "۷"},
        {"ordinal": 3, "title": "c", "fasl": "x", "digit_str": "۹"},
    ]
    starts, offset = assign_start_pages(lessons, {}, 20)
    assert starts == [5, 7, 9]
    assert offset == 0


def test_assign_start_pages_duplicate_numbers_raise():
    # Two lessons printed on the same page cannot both start there.
    lessons = [
        {"ordinal": 1, "title": "a", "fasl": "x", "digit_str": "۵"},
        {"ordinal": 2, "title": "b", "fasl": "x", "digit_str": "۵"},
        {"ordinal": 3, "title": "c", "fasl": "x", "digit_str": "۹"},
    ]
    with pytest.raises(ExamBundleError):
        assign_start_pages(lessons, {}, 20)


# --------------------------------------------------------------------------
# unit: splitting
# --------------------------------------------------------------------------

def test_split_synthetic_three_chapters_exact_names():
    bundle = split_into_chapters(_synthetic_result(), "سوم", "ریاضی")
    assert bundle["method"] == "toc"
    chapters = bundle["chapters"]
    assert len(chapters) == 3
    assert [c["filename"] for c in chapters] == [
        "سوم ریاضی درس اول آشنایی با الفبا.txt",
        "سوم ریاضی درس دوم حرف‌های تازه.txt",
        "سوم ریاضی درس سوم شمارش.txt",
    ]
    assert [c["start_page"] for c in chapters] == [3, 5, 7]
    assert [c["end_page"] for c in chapters] == [4, 6, 9]
    # raster image on p3 -> lesson 1; vector image on p5 -> lesson 2
    assert chapters[0]["images"] == ["img_002"]
    assert chapters[1]["images"] == ["img_003"]
    assert chapters[2]["images"] == []
    # image manifest: vector -> chart, overlay label counted, caption kept
    manifest_images = {i["id"]: i for i in bundle["images"]}
    assert manifest_images["img_003"]["type"] == "chart"
    assert manifest_images["img_002"]["type"] == "figure"
    assert manifest_images["img_002"]["labels"] == 1
    assert manifest_images["img_002"]["caption"] == "آشنایی با الفبا"
    # the cover image (p1) belongs to no chapter
    assert bundle["unassigned_images"] == 1
    # chapter text contains its body and the page markers
    assert "متن درس اول است." in chapters[0]["text"]
    assert "===== Page 3 =====" in chapters[0]["text"]


def test_split_without_toc_raises_persian_error():
    result = _synthetic_result()
    result["pages"][1]["blocks"] = [_tb("مقدمه")]
    with pytest.raises(ExamBundleError) as exc:
        split_into_chapters(result, "سوم", "ریاضی")
    assert "فهرست" in str(exc.value)


def test_split_fasl_fallback_when_no_toc():
    result = {
        "filename": "x.pdf",
        "stats": {"pages": 4, "words": 10, "images": 0, "tables": 0},
        "images": [],
        "pages": [
            _page(1, [_tb("مقدمه")]),
            _page(2, [_tb("فصل اول: الفبا", "heading"), _tb("متن فصل اول.")]),
            _page(3, [_tb("ادامه.")]),
            _page(4, [_tb("فصل دوم: عددها", "heading"), _tb("متن فصل دوم.")]),
        ],
    }
    bundle = split_into_chapters(result, "چهارم", "مطالعات اجتماعی")
    assert bundle["method"] == "fasl"
    chapters = bundle["chapters"]
    assert len(chapters) == 2
    assert chapters[0]["filename"] == (
        "چهارم مطالعات اجتماعی فصل اول الفبا.txt")
    assert chapters[1]["start_page"] == 4


def test_split_fasl_fallback_c405_bare_headings_and_table_cell():
    """C405 (ریاضی چهارم): bare «فصل ۱» body headings (5 chars, so the
    old len(head) > 5 check missed them), فصل ۴ only as a table cell,
    and titled فصل headings on the contents page (which must supply
    titles, never start pages)."""
    result = {
        "filename": "C405.pdf",
        "stats": {"pages": 160, "words": 100, "images": 0, "tables": 1},
        "images": [],
        "pages": [
            _page(6, [
                _tb("فصل ۱ اعداد و الگوها", "heading"),
                _tb("فصل ۲ کسر", "heading"),
                _tb("فصل ۳ ضرب و تقسیم", "heading"),
                _tb("فصل ۴ اندازه‌گیری", "heading"),
                _tb("فصل ۵ عدد مخلوط و عدد اعشاری", "heading"),
                _tb("فصل ۶ شکل‌های هندسی", "heading"),
                _tb("فصل ۷ آمار و احتمال", "heading"),
            ]),
            _page(7, [_tb("فصل ۱", "heading"), _tb("متن فصل یک.")]),
            _page(29, [_tb("فصل ۲", "heading")]),
            _page(51, [_tb("فصل ۳", "heading")]),
            _page(81, [{"type": "table", "rows": [
                ["فصل ۴\nاندازه گیری"], ["فصل ۴"], ["اندازه گیری"],
            ]}]),
            _page(103, [_tb("فصل ۵", "heading")]),
            _page(125, [_tb("فصل ۶", "heading")]),
            _page(147, [_tb("فصل ۷", "heading")]),
            _page(160, [_tb("پایان.")]),
        ],
    }
    bundle = split_into_chapters(result, "چهارم", "ریاضی")
    assert bundle["method"] == "fasl"
    chapters = bundle["chapters"]
    assert len(chapters) == 7
    assert [c["start_page"] for c in chapters] == [7, 29, 51, 81, 103, 125, 147]
    assert [c["end_page"] for c in chapters] == [28, 50, 80, 102, 124, 146, 160]
    assert chapters[0]["title"] == "فصل ۱ اعداد و الگوها"
    assert chapters[1]["title"] == "فصل ۲ کسر"
    assert chapters[3]["title"] == "فصل ۴ اندازه گیری"
    assert chapters[6]["title"] == "فصل ۷ آمار و احتمال"
    assert chapters[0]["filename"] == "چهارم ریاضی فصل ۱ اعداد و الگوها.txt"
    assert chapters[3]["filename"] == "چهارم ریاضی فصل ۴ اندازه گیری.txt"


def test_build_bundle_writes_zip_manifest_readme(tmp_path):
    result = _synthetic_result()
    job_dir = _fake_job_dir(tmp_path, result)
    summary = build_exam_bundle(job_dir, result, "سوم", "ریاضی")
    assert summary["status"] == "ready"
    assert summary["chapters"] == 3
    assert summary["images"] == 2  # only chapter images; cover is unassigned
    assert summary["unassigned_images"] == 1  # cover img_001
    zpath = job_dir / "exam-bundle.zip"
    assert zpath.exists()
    with zipfile.ZipFile(zpath) as zf:
        names = set(zf.namelist())
        detail = json.loads(zf.read("images-manifest.json"))
    assert "chapters/سوم ریاضی درس اول آشنایی با الفبا.txt" in names
    assert "images/img_002.jpg" in names
    assert "images-manifest.json" in names
    assert "README_FA.txt" in names
    assert detail["chapters"][0]["fasl"] == "فصل اول: الفبا"
    assert detail["chapters"][1]["images"] == ["img_003"]
    manifest = json.loads((job_dir / "exam-manifest.json").read_text("utf-8"))
    assert manifest == summary
    assert (job_dir / "exam" / "README_FA.txt").exists()


# --------------------------------------------------------------------------
# unit: real G04 book (the acceptance case)
# --------------------------------------------------------------------------

@pytest.mark.skipif(not G04_RESULT.exists(),
                    reason="G04 extraction result not present")
def test_g04_splits_into_22_lessons():
    result = json.loads(G04_RESULT.read_text("utf-8"))
    bundle = split_into_chapters(result, "چهارم", "مطالعات اجتماعی")
    chapters = bundle["chapters"]
    assert len(chapters) == 22
    assert chapters[0]["filename"] == (
        "چهارم مطالعات اجتماعی درس اول همسایه‌ی ما.txt")
    assert [c["start_page"] for c in chapters] == [
        10, 13, 18, 23, 32, 38, 42, 46, 50, 55, 60, 65, 70, 73, 82, 87,
        93, 98, 102, 108, 111, 113]
    total_images = sum(len(c["images"]) for c in chapters)
    assert total_images == 518
    assert chapters[0]["fasl"] == "فصل اول: محله‌ی ما"
    assert chapters[-1]["title"] == "روزهای مهم"


# --------------------------------------------------------------------------
# API: the web toggle
# --------------------------------------------------------------------------

@pytest.fixture()
def isolated_jobs(tmp_path, monkeypatch):
    jobs_dir = tmp_path / "jobs"
    jobs_dir.mkdir()
    monkeypatch.setattr(main_mod, "JOBS_DIR", jobs_dir)
    monkeypatch.setattr(main_mod, "BASE_DIR", tmp_path)
    yield jobs_dir
    main_mod.jobs.clear()


def _wait_done(client, job_id, timeout=120):
    deadline = time.time() + timeout
    while time.time() < deadline:
        s = client.get(f"/api/jobs/{job_id}")
        assert s.status_code == 200, s.text
        j = s.json()
        if j["status"] == "done":
            return j
        if j["status"] == "error":
            raise AssertionError(f"job failed: {j}")
        time.sleep(0.5)
    raise AssertionError("job timed out")


def _toc_pdf(tmp_path: Path) -> Path:
    """A 7-page Persian PDF: cover, real TOC, 3 lessons (reportlab).

    Heading sizes (22-24pt) are ~2x the 11pt body so the extractor's
    per-page median heuristic marks them as headings.
    """
    font = get_font()
    pdfmetrics.registerFont(TTFont("Vazir", str(font)))
    out = tmp_path / "toc_book.pdf"
    w, h = A4
    c = canvas.Canvas(str(out), pagesize=A4)
    # p1: cover
    c.setFont("Vazir", 24)
    c.drawRightString(w - 50, h - 100, visual("کتاب نمونه"))
    c.setFont("Vazir", 11)
    c.drawRightString(w - 50, h - 140, visual("برای آزمون"))
    c.showPage()
    # p2: contents
    c.setFont("Vazir", 24)
    c.drawRightString(w - 50, h - 80, visual("فهرست"))
    c.setFont("Vazir", 22)
    c.drawRightString(w - 50, h - 120, visual("فصل اول: الفبا"))
    c.setFont("Vazir", 11)
    c.drawRightString(w - 50, h - 150, visual("درس اول: آشنایی با الفبا ۳"))
    c.drawRightString(w - 50, h - 180, visual("درس دوم: حرف‌های تازه ۵"))
    c.setFont("Vazir", 22)
    c.drawRightString(w - 50, h - 210, visual("فصل دوم: عددها"))
    c.setFont("Vazir", 11)
    c.drawRightString(w - 50, h - 240, visual("درس سوم: شمارش ۷"))
    c.showPage()
    for title, body in [
            ("آشنایی با الفبا", "متن درس اول است."),
            (None, "ادامهٔ درس اول."),
            ("حرف‌های تازه", "متن درس دوم است."),
            (None, "ادامهٔ درس دوم."),
            ("شمارش", "متن درس سوم است.")]:
        if title:
            c.setFont("Vazir", 22)
            c.drawRightString(w - 50, h - 100, visual(title))
        c.setFont("Vazir", 11)
        c.drawRightString(w - 50, h - 140, visual(body))
        c.showPage()
    c.save()
    return out


def _upload(client, path: Path, data=None):
    with open(path, "rb") as fh:
        return client.post("/api/extract",
                           files={"file": (path.name, fh)},
                           data=data or {})


def test_upload_off_by_default(isolated_jobs):
    """No exam fields -> OFF: job done, no exam bundle, no manifest."""
    with TestClient(app) as client:
        r = _upload(client, SAMPLES / "sample_fa.pdf")
        assert r.status_code == 200, r.text
        job_id = r.json()["job_id"]
        j = _wait_done(client, job_id)
        assert j["save_to_exam"] is False
        assert j["exam"] is None
        assert client.get(f"/api/jobs/{job_id}/exam-bundle").status_code == 404
        assert client.get(f"/api/jobs/{job_id}/exam-manifest").status_code == 404


def test_upload_on_without_grade_subject_is_400(isolated_jobs):
    with TestClient(app) as client:
        r = _upload(client, SAMPLES / "sample_fa.pdf",
                    data={"save_to_exam": "true"})
        assert r.status_code == 400
        r = _upload(client, SAMPLES / "sample_fa.pdf",
                    data={"save_to_exam": "true", "grade": "چهارم"})
        assert r.status_code == 400


def test_upload_on_with_toc_builds_bundle(isolated_jobs, tmp_path):
    pdf = _toc_pdf(tmp_path)
    with TestClient(app) as client:
        r = _upload(client, pdf, data={"save_to_exam": "true",
                                       "grade": "سوم", "subject": "ریاضی"})
        assert r.status_code == 200, r.text
        job_id = r.json()["job_id"]
        j = _wait_done(client, job_id)
        assert j["save_to_exam"] is True
        assert j["exam"]["status"] == "ready"
        assert j["exam"]["chapters"] == 3
        assert j["exam"]["chapter_files"][0] == (
            "سوم ریاضی درس اول آشنایی با الفبا.txt")
        z = client.get(f"/api/jobs/{job_id}/exam-bundle")
        assert z.status_code == 200
        assert z.headers["content-type"] == "application/zip"
        with zipfile.ZipFile(io.BytesIO(z.content)) as zf:
            names = set(zf.namelist())
            detail = json.loads(zf.read("images-manifest.json"))
        assert "chapters/سوم ریاضی درس اول آشنایی با الفبا.txt" in names
        assert "chapters/سوم ریاضی درس سوم شمارش.txt" in names
        assert "README_FA.txt" in names
        assert detail["chapters"][0]["fasl"] == "فصل اول: الفبا"
        m = client.get(f"/api/jobs/{job_id}/exam-manifest")
        assert m.status_code == 200
        assert m.json()["status"] == "ready"
        assert m.json()["chapters"] == 3


def test_upload_on_without_toc_keeps_extraction_ok(isolated_jobs):
    """A book with no usable TOC: extraction still succeeds; the exam
    part reports a Persian error instead of failing the job."""
    with TestClient(app) as client:
        r = _upload(client, SAMPLES / "sample_fa.pdf",
                    data={"save_to_exam": "true",
                          "grade": "چهارم", "subject": "مطالعات اجتماعی"})
        assert r.status_code == 200, r.text
        job_id = r.json()["job_id"]
        j = _wait_done(client, job_id)
        assert j["status"] == "done"
        assert j["exam"]["status"] == "error"
        assert "فهرست" in j["exam"]["error"]
        assert client.get(f"/api/jobs/{job_id}/exam-bundle").status_code == 404

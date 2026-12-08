"""Search index + concepts endpoint tests (Mini App Phase 2.2).

The search index is deterministic: Persian normalization must match
the Mini App Worker's normalizeFa exactly (Arabic ي/ك -> Persian,
tashkeel stripped, ZWNJ -> space), so a query typed with Arabic
letters or half-spaces still finds the book's own spelling.
"""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

import app.main as main_mod
from app.main import app
from app.search_index import (
    build_search_index,
    normalize_search_text,
    page_plain_text,
    tokenize_search_text,
)


def test_normalize_arabic_letters():
    assert normalize_search_text("كتاب يادگيرى") == "کتاب یادگیری"


def test_normalize_diacritics_and_zwnj():
    # «اوّل» -> «اول» (tashkeel dropped); ZWNJ becomes a space.
    assert normalize_search_text("اوّلین محلّه‌ی ما") == "اولین محله ی ما"
    assert normalize_search_text("می‌شود") == "می شود"


def test_tokenize_min_length_and_punctuation():
    assert tokenize_search_text("بهداشت فردی، پوست! (ناخن)") == [
        "بهداشت", "فردی", "پوست", "ناخن",
    ]
    # Single letters/digits are not search words.
    assert tokenize_search_text("الف ب ۱ ۲") == ["الف"]


def test_tokenize_keeps_persian_digits_in_words():
    assert "۱۲" in tokenize_search_text("فصل ۱۲")
    assert "covid19" in tokenize_search_text("covid19 چیست؟")


def test_page_plain_text():
    page = {"page": 1, "blocks": [
        {"type": "heading", "text": "فصل ۱"},
        {"type": "text", "text": "بهداشت فردی یعنی نظافت بدن."},
        {"type": "table", "rows": [["الف", "ب"], ["۱", "۲"]]},
        {"type": "image"},
    ]}
    text = page_plain_text(page)
    assert "فصل ۱" in text
    assert "بهداشت فردی یعنی نظافت بدن." in text
    assert "الف | ب" in text


def _result():
    return {
        "filename": "sample.docx",
        "pages": [
            {"page": 1, "blocks": [
                {"type": "heading", "text": "فصل ۱: بهداشت فردی"},
                {"type": "text", "text": "بهداشت فردی یعنی رعایت نظافت بدن."},
            ]},
            {"page": 2, "blocks": [
                {"type": "heading", "text": "فصل ۲: پوست"},
                {"type": "text", "text": "پوست از سه لایه تشکیل شده است. بهداشت پوست مهم است."},
            ]},
        ],
    }


def test_build_search_index_pages_and_words():
    idx = build_search_index(_result())
    assert [p["page"] for p in idx["pages"]] == [1, 2]
    assert "بهداشت فردی یعنی رعایت نظافت بدن." in idx["pages"][0]["text"]
    # «بهداشت» is on both pages; «پوست» only on page 2.
    assert idx["index"]["بهداشت"] == [1, 2]
    assert idx["index"]["پوست"] == [2]
    # Arabic-letter query words hit the same normalized key.
    assert "کتاب" not in idx["index"]


def test_build_search_index_empty_result():
    assert build_search_index({}) == {"pages": [], "index": {}}
    assert build_search_index({"pages": []}) == {"pages": [], "index": {}}


def test_build_search_index_arabic_spelling_matches():
    # The book writes «يادگيرى» with Arabic letters; the index key is
    # the Persian spelling, so the Worker's normalized query matches.
    result = {"pages": [{"page": 1, "blocks": [
        {"type": "text", "text": "يادگيرى زبان"},
    ]}]}
    idx = build_search_index(result)
    assert idx["index"]["یادگیری"] == [1]


@pytest.fixture()
def isolated_jobs(tmp_path, monkeypatch):
    jobs_dir = tmp_path / "jobs"
    jobs_dir.mkdir()
    monkeypatch.setattr(main_mod, "JOBS_DIR", jobs_dir)
    monkeypatch.setattr(main_mod, "BASE_DIR", tmp_path)
    yield jobs_dir
    main_mod.jobs.clear()


def test_concepts_endpoint_serves_concepts_json(isolated_jobs):
    job_id = "conceptjob1"
    d = isolated_jobs / job_id
    d.mkdir()
    payload = {"concepts": {"c1": {"term": "بهداشت", "page": 1,
                                   "explanation": "رعایت نظافت بدن.",
                                   "example": "شستن دست‌ها.",
                                   "related": [], "chapter": "فصل ۱"}},
               "by_chapter": []}
    (d / "concepts.json").write_text(
        json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    with TestClient(app) as client:
        r = client.get(f"/api/jobs/{job_id}/concepts")
    assert r.status_code == 200, r.text
    assert r.json()["concepts"]["c1"]["term"] == "بهداشت"


def test_concepts_endpoint_404_without_file(isolated_jobs):
    with TestClient(app) as client:
        r = client.get("/api/jobs/no-such-job/concepts")
    assert r.status_code == 404


def test_concepts_endpoint_409_while_running(isolated_jobs, monkeypatch):
    main_mod.jobs["runningjob"] = {"job_id": "runningjob",
                                   "status": "processing"}
    with TestClient(app) as client:
        r = client.get("/api/jobs/runningjob/concepts")
    assert r.status_code == 409

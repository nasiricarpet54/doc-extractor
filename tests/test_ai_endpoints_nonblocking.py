"""Concurrency proof: the AI question endpoints must not block the
event loop while a slow provider call runs.

Regression test for the 0.22.0 deploy incident, where a slow Gemini
call inside /api/proofread-questions wedged the whole server (every
endpoint hung until the ~120s AI call finished) and the uvicorn
process had to be SIGKILLed. The three AI endpoints run their
synchronous provider calls in a worker thread (asyncio.to_thread),
so a concurrent request answers promptly while the AI call is still
in flight.

With a stubbed provider that sleeps SLOW_S synchronously, a GET /
issued at the same time as the AI POST must finish in well under
SLOW_S; on the old (blocking) code the GET cannot even start until
the sleep ends, so it takes ~SLOW_S. No real AI calls.
"""

from __future__ import annotations

import asyncio
import json
import time

import httpx

import app.exam_questions as eq
from app.main import app

PROVIDERS = json.dumps([{"id": "fake", "type": "custom",
                         "api_key": "sk-test",
                         "base_url": "http://127.0.0.1:9",
                         "model": "m"}])

SLOW_S = 3.0
FAST_LIMIT_S = 1.5


def _q(n):
    return {"number": n, "question_text": f"سؤال {n}؟",
            "options": ["یک", "دو", "سه", "چهار"]}


def _run_concurrent(url, payload):
    """POST the AI endpoint and GET / at the same time. Returns
    (seconds until GET answered, seconds until POST answered, GET
    response, POST response)."""

    async def _run():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport,
                                     base_url="http://test") as client:
            t0 = time.monotonic()
            post = asyncio.create_task(client.post(url, data=payload))
            get = asyncio.create_task(client.get("/"))
            get_resp = await get
            get_dt = time.monotonic() - t0
            post_resp = await post
            post_dt = time.monotonic() - t0
        return get_dt, post_dt, get_resp, post_resp

    return asyncio.run(_run())


def test_proofread_does_not_block_event_loop(monkeypatch):
    """A slow provider inside /api/proofread-questions must not hold
    up a concurrent GET /."""

    def slow_complete_any(provider_or_list, system, user):
        time.sleep(SLOW_S)  # synchronous sleep: the real provider blocks
        return json.dumps({"1": []}, ensure_ascii=False)

    monkeypatch.setattr(eq, "complete_any", slow_complete_any)
    payload = {"questions": json.dumps([_q(1)], ensure_ascii=False),
               "ai_providers": PROVIDERS}
    get_dt, post_dt, get_resp, post_resp = _run_concurrent(
        "/api/proofread-questions", payload)
    assert get_resp.status_code == 200, get_resp.text
    assert post_dt >= SLOW_S - 0.5, post_dt  # the slow call really ran
    assert get_dt < FAST_LIMIT_S, (
        f"GET / took {get_dt:.2f}s while the AI call was in flight — "
        "the event loop is blocked")
    assert post_resp.json()["ok"] is True, post_resp.text


def test_answer_does_not_block_event_loop(monkeypatch):
    """Same proof for /api/answer-questions."""

    def slow_complete_any(provider_or_list, system, user):
        time.sleep(SLOW_S)
        return json.dumps({"1": "B"}, ensure_ascii=False)

    monkeypatch.setattr(eq, "complete_any", slow_complete_any)
    payload = {"questions": json.dumps([_q(1)], ensure_ascii=False),
               "ai_providers": PROVIDERS}
    get_dt, post_dt, get_resp, post_resp = _run_concurrent(
        "/api/answer-questions", payload)
    assert get_resp.status_code == 200, get_resp.text
    assert post_dt >= SLOW_S - 0.5, post_dt
    assert get_dt < FAST_LIMIT_S, (
        f"GET / took {get_dt:.2f}s while the AI call was in flight — "
        "the event loop is blocked")
    assert post_resp.json()["ok"] is True, post_resp.text
    assert post_resp.json()["answers"] == {"1": "B"}


def test_explain_does_not_block_event_loop(monkeypatch):
    """Same proof for /api/explain-questions (its batch goes through
    _call_ai, not complete_any)."""

    def slow_call_ai(provider_or_list, system, user):
        time.sleep(SLOW_S)
        return json.dumps([{"number": 1,
                            "explanation": "چون گزینهٔ ب درست است."}],
                          ensure_ascii=False)

    monkeypatch.setattr(eq, "_call_ai", slow_call_ai)
    row = _q(1)
    row["correct_option"] = "B"
    payload = {"questions": json.dumps([row], ensure_ascii=False),
               "ai_providers": PROVIDERS}
    get_dt, post_dt, get_resp, post_resp = _run_concurrent(
        "/api/explain-questions", payload)
    assert get_resp.status_code == 200, get_resp.text
    assert post_dt >= SLOW_S - 0.5, post_dt
    assert get_dt < FAST_LIMIT_S, (
        f"GET / took {get_dt:.2f}s while the AI call was in flight — "
        "the event loop is blocked")
    assert post_resp.json()["ok"] is True, post_resp.text
    assert post_resp.json()["explanations"] == {
        "1": "چون گزینهٔ ب درست است."}

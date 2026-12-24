# ruff: noqa: S101
"""Hardening features: TPM/USD limits, prompt-version namespace + invalidation,
SSE replay identity, async audit queue overflow policy."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from tests.conftest import ADMIN_HEADERS


async def _create_key(client: httpx.AsyncClient, **body: Any) -> str:
    resp = await client.post("/admin/keys", json=body, headers=ADMIN_HEADERS)
    assert resp.status_code == 200, resp.text
    return str(resp.json()["api_key"])


async def test_tpm_limit_returns_429(chat: Any, client: httpx.AsyncClient) -> None:
    key = await _create_key(client, name="tpm", tenant_id="tpm-t", rpm_limit=1000,
                            tpm_limit=10)
    resp = await chat("Explain quantum entanglement in considerable detail please",
                      key=key)
    assert resp.status_code == 429
    assert resp.headers.get("retry-after")
    assert "tpm" in resp.text.lower()


async def test_daily_usd_budget_returns_429(chat: Any, client: httpx.AsyncClient) -> None:
    key = await _create_key(client, name="usd", tenant_id="usd-t", rpm_limit=1000,
                            daily_usd_budget=0.0)
    resp = await chat("What is the capital of France?", key=key)
    assert resp.status_code == 429
    assert "budget" in resp.text.lower() or "usd" in resp.text.lower()


async def test_prompt_version_isolates_and_delete_invalidates(
    chat: Any, client: httpx.AsyncClient
) -> None:
    prompt = "What is the capital of Norway?"
    r1 = await chat(prompt, headers={"X-Prompt-Version": "v1"})
    assert r1.headers["x-cache-status"] == "MISS"
    r2 = await chat(prompt, headers={"X-Prompt-Version": "v2"})
    assert r2.headers["x-cache-status"] == "MISS"
    r3 = await chat(prompt, headers={"X-Prompt-Version": "v1"})
    assert r3.headers["x-cache-status"] == "HIT-L1"
    # unauthenticated delete rejected
    bad = await client.delete("/admin/cache", params={"prompt_version": "v1"})
    assert bad.status_code == 401
    deleted = await client.delete("/admin/cache", params={"prompt_version": "v1"},
                                  headers=ADMIN_HEADERS)
    assert deleted.status_code == 200
    assert deleted.json()["purged"] >= 1
    r4 = await chat(prompt, headers={"X-Prompt-Version": "v1"})
    assert r4.headers["x-cache-status"] == "MISS"
    r5 = await chat(prompt, headers={"X-Prompt-Version": "v2"})
    assert r5.headers["x-cache-status"] == "HIT-L1"


def _assemble_sse(text: str) -> str:
    parts: list[str] = []
    for line in text.splitlines():
        if not line.startswith("data:"):
            continue
        data = line[5:].strip()
        if data == "[DONE]":
            continue
        chunk = json.loads(data)
        assert chunk["object"] == "chat.completion.chunk"
        delta = chunk["choices"][0]["delta"]
        if delta.get("content"):
            parts.append(delta["content"])
    return "".join(parts)


async def test_sse_hit_replay_identical_to_miss(chat: Any) -> None:
    prompt = "Describe the water cycle briefly."
    miss = await chat(prompt, stream=True)
    assert miss.headers["x-cache-status"] == "MISS"
    assert miss.text.rstrip().endswith("data: [DONE]")
    hit = await chat(prompt, stream=True)
    assert hit.headers["x-cache-status"] == "HIT-L1"
    assert hit.text.rstrip().endswith("data: [DONE]")
    assert _assemble_sse(hit.text) == _assemble_sse(miss.text)
    assert _assemble_sse(hit.text)


async def test_audit_queue_overflow_drops_and_counts(gateway: SimpleNamespace) -> None:
    state = gateway.state
    queue = state.audit_queue
    # Fill the bounded queue directly; enqueue must drop, never block/raise.
    filler = {"request_id": "filler"}
    filled = 0
    while not queue.full():
        queue.put_nowait(filler)
        filled += 1
    assert filled == queue.maxsize
    before = state.audit_dropped_count() if hasattr(state, "audit_dropped_count") else None
    accepted = state.enqueue_audit({"request_id": "overflow"})
    assert accepted is False
    if before is not None:
        assert state.audit_dropped_count() == before + 1
    # drain so shutdown flush is fast
    while not queue.empty():
        queue.get_nowait()
        queue.task_done()


async def test_audit_rows_land_asynchronously(chat: Any, client: httpx.AsyncClient) -> None:
    await chat("What is the largest desert on Earth?")
    for _ in range(50):
        resp = await client.get("/admin/audit", headers=ADMIN_HEADERS)
        if resp.json():
            break
        await asyncio.sleep(0.05)
    rows = resp.json()
    assert rows and rows[0]["cache_status"] in {"MISS", "HIT-L1", "HIT-L2"}


@pytest.mark.parametrize("version", ["v9", "2026-12-25"])
async def test_prompt_version_header_echoed_in_entries(
    chat: Any, client: httpx.AsyncClient, version: str
) -> None:
    await chat(f"Unique prompt for version {version} test?",
               headers={"X-Prompt-Version": version})
    resp = await client.get("/admin/cache/entries", headers=ADMIN_HEADERS)
    assert resp.status_code == 200
    assert any(e.get("prompt_version") == version for e in resp.json())

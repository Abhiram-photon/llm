# ruff: noqa: S101  (asserts are the test mechanism)
import json

import httpx

DEMO = "sk-demo-test-key-0000000001"


async def _chaos(client, admin_headers, provider: str, enabled: bool) -> httpx.Response:  # type: ignore[no-untyped-def]
    return await client.post(
        f"/admin/providers/{provider}/chaos",
        json={"enabled": enabled},
        headers=admin_headers,
    )


async def _providers(client, admin_headers) -> dict:  # type: ignore[no-untyped-def]
    rows = (await client.get("/admin/providers", headers=admin_headers)).json()
    return {r["name"]: r for r in rows}


async def test_health_models_metrics(client: httpx.AsyncClient, chat) -> None:  # type: ignore[no-untyped-def]
    live = await client.get("/health/live")
    assert live.status_code == 200
    assert live.json() == {"status": "ok"}
    assert live.headers["x-request-id"]

    ready = await client.get("/health/ready")
    assert ready.status_code == 200
    body = ready.json()
    assert body["status"] == "ok"
    assert body["checks"]["db"] == "ok"
    assert body["checks"]["cache"] == "ok"
    assert body["checks"]["vector"] == "ok"
    assert body["checks"]["cache_backend"] == "memory"
    assert body["checks"]["vector_backend"] == "memory"

    models = await client.get("/v1/models", headers={"Authorization": f"Bearer {DEMO}"})
    assert models.status_code == 200
    data = models.json()
    assert data["object"] == "list"
    ids = [m["id"] for m in data["data"]]
    assert ids == ["mock-llm", "gpt-4o-mini", "gemini-1.5-flash", "llama-3.1-8b-instant"]
    assert all(m["object"] == "model" and m["owned_by"] for m in data["data"])
    # models requires auth in this implementation
    assert (await client.get("/v1/models")).status_code == 401

    await chat("Metrics prompt unique?")
    await chat("Metrics prompt unique?")
    metrics = await client.get("/metrics")
    assert metrics.status_code == 200
    assert "text/plain" in metrics.headers["content-type"]
    for name in (
        "gateway_requests_total",
        "cache_hits_total",
        "cache_latency_seconds",
        "provider_failovers_total",
        "cost_saved_usd_total",
        "circuit_breaker_state",
    ):
        assert name in metrics.text


async def test_sse_streaming_miss_and_hit(chat) -> None:  # type: ignore[no-untyped-def]
    prompt = "Count from one to three."
    miss = await chat(prompt, stream=True)
    assert miss.status_code == 200
    assert miss.headers["x-cache-status"] == "MISS"
    assert "text/event-stream" in miss.headers["content-type"]
    assert miss.text.rstrip().endswith("data: [DONE]")

    hit = await chat(prompt, stream=True)
    assert hit.status_code == 200
    assert hit.headers["x-cache-status"] == "HIT-L1"
    assert float(hit.headers["x-cost-saved-usd"]) > 0
    assert hit.text.rstrip().endswith("data: [DONE]")

    # chunks are chat.completion.chunk objects whose deltas reassemble
    for resp in (miss, hit):
        deltas: list[str] = []
        finishes: list[object] = []
        for line in resp.text.splitlines():
            if not line.startswith("data: ") or line == "data: [DONE]":
                continue
            chunk = json.loads(line[len("data: "):])
            assert chunk["object"] == "chat.completion.chunk"
            assert chunk["model"] == "mock-llm"
            delta = chunk["choices"][0]["delta"]
            if delta.get("content"):
                deltas.append(delta["content"])
            finishes.append(chunk["choices"][0]["finish_reason"])
        assert "".join(deltas) == f"Mock response to: {prompt}"
        assert finishes[-1] == "stop"


async def test_chaos_failover_gpt_to_mock(chat, client, admin_headers) -> None:  # type: ignore[no-untyped-def]
    resp = await _chaos(client, admin_headers, "openai", True)
    assert resp.json() == {"name": "openai", "chaos_enabled": True}
    result = await chat(
        "Explain photosynthesis in one sentence.",
        model="gpt-4o-mini",
        headers={"X-Cache-Bypass": "true"},
    )
    assert result.status_code == 200
    assert result.headers["x-cache-status"] == "BYPASS"
    assert result.headers["x-provider-used"] == "mock"
    assert result.json()["choices"][0]["message"]["content"]
    providers = await _providers(client, admin_headers)
    assert providers["openai"]["chaos_enabled"] is True
    assert providers["openai"]["failures"] == 1
    await _chaos(client, admin_headers, "openai", False)


async def test_circuit_opens_after_three_failures_and_reset(  # type: ignore[no-untyped-def]
    chat, client, admin_headers
) -> None:
    await _chaos(client, admin_headers, "openai", True)
    for prompt in (
        "Describe gravity in one sentence.",
        "Name the tallest mountain on Earth.",
        "Which gas do plants absorb from the air?",
    ):
        resp = await chat(prompt, model="gpt-4o-mini", headers={"X-Cache-Bypass": "true"})
        assert resp.status_code == 200
        assert resp.headers["x-provider-used"] == "mock"
    providers = await _providers(client, admin_headers)
    assert providers["openai"]["state"] == "open"
    assert providers["openai"]["failures"] == 3

    # open circuit short-circuits to mock without calling openai again
    resp = await chat(
        "How many minutes are there in a day?",
        model="gpt-4o-mini",
        headers={"X-Cache-Bypass": "true"},
    )
    assert resp.status_code == 200
    assert resp.headers["x-provider-used"] == "mock"
    providers = await _providers(client, admin_headers)
    assert providers["openai"]["failures"] == 3  # unchanged while open

    await _chaos(client, admin_headers, "openai", False)
    reset = await client.post("/admin/providers/openai/reset", headers=admin_headers)
    assert reset.json() == {"name": "openai", "state": "closed"}
    providers = await _providers(client, admin_headers)
    assert providers["openai"]["state"] == "closed"
    assert providers["openai"]["failures"] == 0


async def test_mock_chaos_uncached_fails_cached_served_then_recovers(  # type: ignore[no-untyped-def]
    chat, client, admin_headers
) -> None:
    prompt = "What is the freezing point of water?"
    assert (await chat(prompt)).headers["x-cache-status"] == "MISS"
    await _chaos(client, admin_headers, "mock", True)
    cached = await chat(prompt)
    assert cached.status_code == 200
    assert cached.headers["x-cache-status"] == "HIT-L1"
    uncached = await chat(
        "Give one example of a mammal.", headers={"X-Cache-Bypass": "true"}
    )
    assert uncached.status_code == 502
    await _chaos(client, admin_headers, "mock", False)
    await client.post("/admin/providers/mock/reset", headers=admin_headers)
    recovered = await chat(
        "Give one example of a mammal.", headers={"X-Cache-Bypass": "true"}
    )
    assert recovered.status_code == 200
    assert recovered.headers["x-provider-used"] == "mock"


async def test_unknown_provider_admin_404(client, admin_headers) -> None:  # type: ignore[no-untyped-def]
    assert (
        await client.post("/admin/providers/nope/reset", headers=admin_headers)
    ).status_code == 404
    assert (await _chaos(client, admin_headers, "nope", True)).status_code == 404


async def test_unconfigured_provider_fails_over_to_mock(chat) -> None:  # type: ignore[no-untyped-def]
    # No OPENAI_API_KEY in test env: openai provider errors, mock serves.
    resp = await chat(
        "Failover without chaos prompt?",
        model="gpt-4o-mini",
        headers={"X-Cache-Bypass": "true"},
    )
    assert resp.status_code == 200
    assert resp.headers["x-provider-used"] == "mock"


async def test_request_id_echoed_when_supplied(chat) -> None:  # type: ignore[no-untyped-def]
    resp = await chat("Request id prompt?", headers={"X-Request-ID": "my-trace-123"})
    assert resp.headers["x-request-id"] == "my-trace-123"

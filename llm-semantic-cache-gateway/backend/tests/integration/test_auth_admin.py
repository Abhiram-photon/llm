# ruff: noqa: S101  (asserts are the test mechanism)
import httpx

DEMO = "sk-demo-test-key-0000000001"


async def test_missing_invalid_and_malformed_keys_401(chat, client) -> None:  # type: ignore[no-untyped-def]
    prompt = "What is the capital of Spain?"
    assert (await chat(prompt, key=None)).status_code == 401
    assert (await chat(prompt, key="sk-not-a-real-key-0000000000")).status_code == 401
    assert (await chat(prompt, key="not-even-the-right-shape")).status_code == 401
    # Authorization header without the Bearer scheme
    resp = await client.post(
        "/v1/chat/completions",
        json={"model": "mock-llm", "messages": [{"role": "user", "content": prompt}]},
        headers={"Authorization": DEMO},
    )
    assert resp.status_code == 401


async def test_revoked_key_401(chat, client, admin_headers, make_key) -> None:  # type: ignore[no-untyped-def]
    created = await make_key("revoked-key", "revoke-tenant")
    assert (await chat("Capital of Portugal?", key=created["api_key"])).status_code == 200
    resp = await client.delete(f"/admin/keys/{created['id']}", headers=admin_headers)
    assert resp.status_code == 200
    assert resp.json() == {"revoked": True}
    assert (await chat("Capital of Portugal?", key=created["api_key"])).status_code == 401


async def test_rpm_limit_429_with_retry_after(chat, make_key) -> None:  # type: ignore[no-untyped-def]
    key = (await make_key("rate-limited-key", "rate-limit-tenant", rpm_limit=2))["api_key"]
    assert (await chat("Name a fruit.", key=key)).status_code == 200
    assert (await chat("Name a metal.", key=key)).status_code == 200
    third = await chat("Name a bird.", key=key)
    assert third.status_code == 429
    assert int(third.headers["retry-after"]) >= 1
    assert third.headers["x-request-id"]


async def test_daily_token_budget_429(chat, make_key) -> None:  # type: ignore[no-untyped-def]
    key = (
        await make_key("budget-key", "budget-tenant", rpm_limit=100, token_budget_daily=1)
    )["api_key"]
    first = await chat("Budget prompt one, please answer at some length.", key=key)
    assert first.status_code == 200
    second = await chat("Budget prompt two.", key=key)
    assert second.status_code == 429
    assert second.headers["retry-after"] == "3600"


async def test_admin_endpoints_require_token(client: httpx.AsyncClient) -> None:
    # Valid bodies are sent so FastAPI body validation (422) cannot mask
    # the admin-auth check (401) inside the handlers.
    cases = [
        ("GET", "/admin/analytics", None),
        ("GET", "/admin/keys", None),
        ("POST", "/admin/keys", {"name": "x"}),
        ("DELETE", "/admin/keys/some-id", None),
        ("GET", "/admin/providers", None),
        ("POST", "/admin/providers/mock/reset", None),
        ("POST", "/admin/providers/mock/chaos", {"enabled": True}),
        ("GET", "/admin/cache/entries", None),
        ("POST", "/admin/cache/purge", {}),
        ("GET", "/admin/audit", None),
    ]
    for method, path, body in cases:
        resp = await client.request(method, path, json=body)
        assert resp.status_code == 401, (method, path)
        resp = await client.request(
            method, path, json=body, headers={"X-Admin-Token": "wrong-token"}
        )
        assert resp.status_code == 401, (method, path)


async def test_admin_keys_crud_and_plaintext_not_listed(  # type: ignore[no-untyped-def]
    client, admin_headers, make_key
) -> None:
    created = await make_key("listed-key", "listing-tenant", rpm_limit=42)
    assert created["name"] == "listed-key"
    assert created["tenant_id"] == "listing-tenant"
    assert created["rpm_limit"] == 42
    assert created["revoked"] is False
    assert created["api_key"].startswith("sk-")
    assert created["key_prefix"] == created["api_key"][:12]
    assert created["tokens_used_today"] == 0
    assert created["created_at"]

    listed = await client.get("/admin/keys", headers=admin_headers)
    assert listed.status_code == 200
    assert created["api_key"] not in listed.text  # plaintext shown once only
    rows = {row["id"]: row for row in listed.json()}
    assert created["id"] in rows
    assert "api_key" not in rows[created["id"]]
    # seeded demo key is listed too
    assert any(row["name"] == "demo" for row in rows.values())

    # defaults when optional fields omitted
    resp = await client.post("/admin/keys", json={"name": "defaults"}, headers=admin_headers)
    assert resp.status_code == 200
    assert resp.json()["tenant_id"] == "demo"
    assert resp.json()["rpm_limit"] == 60

    # revoke unknown id -> 404
    resp = await client.delete("/admin/keys/does-not-exist", headers=admin_headers)
    assert resp.status_code == 404


async def test_analytics_shape_and_counts(chat, client, admin_headers) -> None:  # type: ignore[no-untyped-def]
    empty = (await client.get("/admin/analytics", headers=admin_headers)).json()
    assert empty["total_requests"] == 0
    assert empty["hit_ratio"] == 0.0
    assert empty["latency_ms"] == {
        "uncached": {"p50": 0.0, "p95": 0.0},
        "l1": {"p50": 0.0, "p95": 0.0},
        "l2": {"p50": 0.0, "p95": 0.0},
    }

    await chat("What is the capital of France?")  # MISS
    await chat("What is the capital of France?")  # HIT-L1
    await chat(
        "What is the capital city of France?", headers={"X-Cache-Threshold": "0.80"}
    )  # HIT-L2
    await chat("Bypass analytics prompt?", headers={"X-Cache-Bypass": "true"})

    data = (await client.get("/admin/analytics", headers=admin_headers)).json()
    assert data["total_requests"] == 4
    assert data["misses"] == 1
    assert data["l1_hits"] == 1
    assert data["l2_hits"] == 1
    assert data["bypasses"] == 1
    assert data["hit_ratio"] == 0.5
    assert data["cost_saved_usd"] > 0
    assert data["cost_spent_usd"] > 0
    for bucket in ("uncached", "l1", "l2"):
        assert set(data["latency_ms"][bucket]) == {"p50", "p95"}
        assert data["latency_ms"][bucket]["p95"] >= data["latency_ms"][bucket]["p50"]
    providers = {p["name"]: p for p in data["providers"]}
    assert set(providers) == {"mock", "openai", "gemini", "groq", "generic"}
    assert providers["mock"]["state"] == "closed"
    assert providers["mock"]["successes"] >= 1


async def test_cache_entries_and_purge(chat, client, admin_headers, make_key) -> None:  # type: ignore[no-untyped-def]
    await chat("What is the longest river in the world?")
    key = (await make_key("purge-key", "purge-tenant"))["api_key"]
    await chat("What is the longest river in the world?", key=key)

    entries = (await client.get("/admin/cache/entries", headers=admin_headers)).json()
    assert len(entries) == 2
    for e in entries:
        assert set(e) == {
            "key", "tenant_id", "model", "prompt_version",
            "preview", "created_at", "ttl_remaining",
        }
        assert e["model"] == "mock-llm"
        assert "longest river" in e["preview"]
        assert 0 < e["ttl_remaining"] <= 3600
    assert {e["tenant_id"] for e in entries} == {"demo", "purge-tenant"}

    limited = (
        await client.get("/admin/cache/entries?limit=1", headers=admin_headers)
    ).json()
    assert len(limited) == 1

    # purge one tenant only
    resp = await client.post(
        "/admin/cache/purge", json={"tenant_id": "purge-tenant"}, headers=admin_headers
    )
    assert resp.json() == {"purged": 1}
    assert (await chat("What is the longest river in the world?", key=key)).headers[
        "x-cache-status"
    ] == "MISS"
    assert (await chat("What is the longest river in the world?")).headers[
        "x-cache-status"
    ] == "HIT-L1"

    # purge everything (empty body and explicit null both work)
    resp = await client.post("/admin/cache/purge", json={}, headers=admin_headers)
    assert resp.json()["purged"] >= 1
    entries = (await client.get("/admin/cache/entries", headers=admin_headers)).json()
    assert entries == []


async def test_audit_log(chat, client, admin_headers) -> None:  # type: ignore[no-untyped-def]
    miss = await chat("Audit prompt unique?")
    hit = await chat("Audit prompt unique?")
    rows = (await client.get("/admin/audit", headers=admin_headers)).json()
    assert len(rows) == 2
    # newest first
    assert rows[0]["request_id"] == hit.headers["x-request-id"]
    assert rows[0]["cache_status"] == "HIT-L1"
    assert rows[0]["cost_usd"] == 0.0
    assert rows[0]["cost_saved_usd"] > 0
    assert rows[1]["request_id"] == miss.headers["x-request-id"]
    assert rows[1]["cache_status"] == "MISS"
    assert rows[1]["cost_usd"] > 0
    assert rows[1]["cost_saved_usd"] == 0.0
    for row in rows:
        assert set(row) == {
            "request_id", "tenant_id", "model", "cache_status", "provider",
            "latency_ms", "prompt_tokens", "completion_tokens", "cost_usd",
            "cost_saved_usd", "created_at",
        }
        assert row["tenant_id"] == "demo"
        assert row["provider"] == "mock"
    limited = (await client.get("/admin/audit?limit=1", headers=admin_headers)).json()
    assert len(limited) == 1

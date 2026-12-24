# ruff: noqa: S101  (asserts are the test mechanism)
"""Regression tests for the production-readiness audit.

Each test pins a bug found by probing the live API with malformed input:
unbounded temperature/max_tokens/model/TTL values, blank key names,
degraded readiness returning HTTP 200, cache-backend failures failing
requests, provider exception text leaking to clients, and unbounded
request bodies.
"""

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from app.config import Settings
from app.main import create_app
from fastapi.testclient import TestClient
from tests.conftest import ADMIN_HEADERS, DEMO_KEY, make_settings

AUTH = {"Authorization": f"Bearer {DEMO_KEY}"}


def _body(**overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "model": "mock-llm",
        "messages": [{"role": "user", "content": "Probe prompt for validation."}],
    }
    body.update(overrides)
    return body


@pytest.mark.parametrize(
    "overrides",
    [
        {"temperature": -1.0},
        {"temperature": 2.5},
        {"temperature": 999},
        {"max_tokens": 0},
        {"max_tokens": -100},
        {"max_tokens": 999_999_999},
        {"model": ""},
        {"model": "bad model with spaces!"},
        {"model": "x" * 200},
        {"messages": []},
        {"messages": [{"role": "user", "content": ""}]},
        {"messages": [{"role": "narrator", "content": "hello"}]},
        {"messages": [{"role": "user", "content": "hello"}] * 101},
    ],
)
async def test_chat_validation_rejects_out_of_range_fields(
    client: httpx.AsyncClient, overrides: dict[str, Any]
) -> None:
    resp = await client.post("/v1/chat/completions", json=_body(**overrides), headers=AUTH)
    assert resp.status_code == 422, resp.text


async def test_chat_validation_rejects_nan_temperature(
    client: httpx.AsyncClient,
) -> None:
    raw = json.dumps(_body(temperature=float("nan")))
    resp = await client.post(
        "/v1/chat/completions",
        content=raw,
        headers={**AUTH, "Content-Type": "application/json"},
    )
    assert resp.status_code == 422, resp.text


async def test_chat_validation_accepts_boundary_values(
    client: httpx.AsyncClient,
) -> None:
    for temp, max_tokens in ((0.0, 1), (2.0, 32768)):
        resp = await client.post(
            "/v1/chat/completions",
            json=_body(
                temperature=temp,
                max_tokens=max_tokens,
                messages=[
                    {"role": "user", "content": f"Boundary probe {temp} {max_tokens}?"}
                ],
            ),
            headers=AUTH,
        )
        assert resp.status_code == 200, resp.text


@pytest.mark.parametrize(
    "payload",
    [
        {"name": ""},
        {"name": "   "},
        {"name": "ok", "tenant_id": ""},
        {"name": "ok", "tenant_id": "bad tenant!"},
        {"name": "ok", "rpm_limit": -1},
    ],
)
async def test_create_key_validation(
    client: httpx.AsyncClient, payload: dict[str, Any]
) -> None:
    resp = await client.post("/admin/keys", json=payload, headers=ADMIN_HEADERS)
    assert resp.status_code == 422, resp.text


async def test_purge_tenant_id_validation(client: httpx.AsyncClient) -> None:
    for payload in ({"tenant_id": ""}, {"tenant_id": "bad tenant!"}):
        resp = await client.post("/admin/cache/purge", json=payload, headers=ADMIN_HEADERS)
        assert resp.status_code == 422, resp.text


@pytest.mark.parametrize(
    "headers",
    [
        {"X-Cache-TTL": "604801"},
        {"X-Cache-TTL": "999999999999"},
        {"X-Cache-TTL": "0"},
        {"X-Cache-TTL": "-5"},
        {"X-Cache-Threshold": "nan"},
        {"X-Cache-Threshold": "1.5"},
    ],
)
async def test_cache_header_bounds(client: httpx.AsyncClient, headers: dict[str, str]) -> None:
    resp = await client.post(
        "/v1/chat/completions", json=_body(), headers={**AUTH, **headers}
    )
    assert resp.status_code == 422, resp.text


async def test_delete_cache_prompt_version_validation(
    client: httpx.AsyncClient,
) -> None:
    for params in ({"prompt_version": ""}, {"prompt_version": "bad version!"}):
        resp = await client.delete("/admin/cache", params=params, headers=ADMIN_HEADERS)
        assert resp.status_code == 422, resp.text
    resp = await client.delete("/admin/cache", headers=ADMIN_HEADERS)
    assert resp.status_code == 422, resp.text


async def test_cache_l1_failure_degrades_to_miss(gateway, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    async def boom(*args: object, **kwargs: object) -> None:
        raise RuntimeError("redis is down")

    monkeypatch.setattr(gateway.state.cache, "get_l1", boom)
    resp = await gateway.client.post(
        "/v1/chat/completions", json=_body(), headers=AUTH
    )
    assert resp.status_code == 200, resp.text
    assert resp.headers["x-cache-status"] == "MISS"


async def test_cache_l2_failure_degrades_to_miss(gateway, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    async def boom(*args: object, **kwargs: object) -> None:
        raise RuntimeError("qdrant is down")

    monkeypatch.setattr(gateway.state.cache, "search_l2_candidates", boom)
    resp = await gateway.client.post(
        "/v1/chat/completions", json=_body(), headers=AUTH
    )
    assert resp.status_code == 200, resp.text
    assert resp.headers["x-cache-status"] == "MISS"


async def test_cache_put_failure_does_not_fail_request(gateway, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    async def boom(*args: object, **kwargs: object) -> None:
        raise RuntimeError("redis write failed")

    monkeypatch.setattr(gateway.state.cache, "put", boom)
    resp = await gateway.client.post(
        "/v1/chat/completions", json=_body(), headers=AUTH
    )
    assert resp.status_code == 200, resp.text
    assert "Mock response to:" in resp.json()["choices"][0]["message"]["content"]


async def test_provider_generic_error_sanitized_at_chat_level(gateway, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    async def boom(*args: object, **kwargs: object) -> None:
        raise RuntimeError("kaboom-secret-internal-path")

    monkeypatch.setattr(gateway.state.providers["mock"], "complete", boom)
    resp = await gateway.client.post(
        "/v1/chat/completions", json=_body(), headers=AUTH
    )
    assert resp.status_code == 502, resp.text
    assert "kaboom" not in resp.text
    assert "secret" not in resp.text
    assert resp.json()["detail"] == "mock provider failed"


def test_unhandled_exception_returns_generic_500(tmp_path: Path) -> None:
    app = create_app(make_settings(tmp_path))
    with TestClient(app, base_url="http://testserver", raise_server_exceptions=False) as tc:
        def broken_factory() -> object:
            raise RuntimeError("db down secret")

        app.state.gateway.session_factory = broken_factory
        resp = tc.get("/admin/analytics", headers=ADMIN_HEADERS)
        assert resp.status_code == 500
        assert resp.json() == {"detail": "internal server error"}
        assert "secret" not in resp.text
        assert resp.headers["x-request-id"]


async def test_keys_list_tokens_used_today_per_key(
    chat, client, admin_headers, make_key  # type: ignore[no-untyped-def]
) -> None:
    k1 = await make_key("count-one", "count-tenant")
    k2 = await make_key("count-two", "count-tenant")
    r1 = await chat("Counting probe one?", key=k1["api_key"])
    r2a = await chat("Counting probe two further?", key=k2["api_key"])
    r2b = await chat("Counting probe three more?", key=k2["api_key"])
    assert {r1.status_code, r2a.status_code, r2b.status_code} == {200}
    expected = {
        k1["id"]: r1.json()["usage"]["total_tokens"],
        k2["id"]: (
            r2a.json()["usage"]["total_tokens"] + r2b.json()["usage"]["total_tokens"]
        ),
    }
    rows = (await client.get("/admin/keys", headers=admin_headers)).json()
    by_id = {row["id"]: row for row in rows}
    for key_id, total in expected.items():
        assert by_id[key_id]["tokens_used_today"] == total
    demo = next(row for row in rows if row["name"] == "demo")
    assert demo["tokens_used_today"] == 0


async def test_cors_allowed_and_disallowed_origins(
    client: httpx.AsyncClient,
) -> None:
    ok = await client.options(
        "/v1/chat/completions",
        headers={
            "Origin": "http://localhost:3000",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "authorization,content-type",
        },
    )
    assert ok.status_code == 200
    assert ok.headers.get("access-control-allow-origin") == "http://localhost:3000"

    evil = await client.options(
        "/v1/chat/completions",
        headers={
            "Origin": "https://evil.example",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "authorization,content-type",
        },
    )
    assert evil.status_code == 400
    assert evil.headers.get("access-control-allow-origin") != "https://evil.example"


async def test_cors_origins_from_settings(tmp_path: Path) -> None:
    app = create_app(make_settings(tmp_path, cors_origins="https://console.example"))
    transport = httpx.ASGITransport(app=app)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as client:
            ok = await client.options(
                "/v1/chat/completions",
                headers={
                    "Origin": "https://console.example",
                    "Access-Control-Request-Method": "POST",
                    "Access-Control-Request-Headers": "authorization",
                },
            )
            assert ok.status_code == 200
            assert ok.headers.get("access-control-allow-origin") == "https://console.example"
            denied = await client.options(
                "/v1/chat/completions",
                headers={
                    "Origin": "http://localhost:3000",
                    "Access-Control-Request-Method": "POST",
                    "Access-Control-Request-Headers": "authorization",
                },
            )
            assert denied.status_code == 400


async def test_body_size_limit_413(client: httpx.AsyncClient) -> None:
    resp = await client.post(
        "/v1/chat/completions",
        content=b"x" * 1_000_001,
        headers={**AUTH, "Content-Type": "application/json"},
    )
    assert resp.status_code == 413, resp.text
    assert resp.json()["detail"] == "request body too large"


async def test_security_headers(client: httpx.AsyncClient, admin_headers) -> None:  # type: ignore[no-untyped-def]
    live = await client.get("/health/live")
    assert live.headers.get("x-content-type-options") == "nosniff"
    admin = await client.get("/admin/analytics", headers=admin_headers)
    assert admin.headers.get("cache-control") == "no-store"
    assert live.headers.get("cache-control") is None


def test_settings_malformed_env_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CACHE_TTL_SECONDS", "not-a-number")
    with pytest.raises(ValueError, match="CACHE_TTL_SECONDS"):
        Settings.from_env()
    monkeypatch.setenv("CACHE_TTL_SECONDS", "3600")
    monkeypatch.setenv("AUDIT_QUEUE_SIZE", "12x")
    with pytest.raises(ValueError, match="AUDIT_QUEUE_SIZE"):
        Settings.from_env()

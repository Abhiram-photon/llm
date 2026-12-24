"""Shared fixtures: fresh in-process ASGI app per test.

Isolation strategy
------------------
``app.main`` builds a module-level ``app = create_app()`` at import time,
reading settings from the environment.  So this conftest sets a safe test
environment *before* importing anything from ``app`` (tmp sqlite file,
5 ms mock latency, known admin/demo credentials, and no Redis/Qdrant/
provider keys, so nothing can reach a real external service).

The app itself is built by the ``create_app(settings)`` factory, so every
test gets a brand-new app instance with its own ``GatewayState``: fresh
sqlite file (``tmp_path``), empty in-memory L1/L2 caches, fresh circuit
breakers, fresh rate limiter, chaos off, and only the seeded demo key.
Tests are therefore order-independent and never need admin-endpoint
resetting.  (Prometheus counters in ``app.metrics`` are process-global by
design; tests must assert on presence / relative change, not absolutes.)
"""
# ruff: noqa: S101  (asserts are the test mechanism)


from __future__ import annotations

import os
import sys
import tempfile
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

# --- environment must be set before importing app.* -------------------------
# Capture any real-service URLs BEFORE they are cleared below: the gated
# suite in tests/integration/test_real_backends.py (REAL_BACKENDS=1, run in
# CI against Postgres/Redis/Qdrant service containers) reads them from here.
REAL_ENV = {
    _name: os.environ.get(_name)
    for _name in (
        "REAL_BACKENDS", "DATABASE_URL", "REDIS_URL", "QDRANT_URL",
        "ADMIN_TOKEN", "DEMO_API_KEY",
    )
}
_BOOT_DIR = tempfile.mkdtemp(prefix="gateway-test-boot-")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{_BOOT_DIR}/boot.db"
os.environ["MOCK_LATENCY_MS"] = "5"
os.environ["ADMIN_TOKEN"] = "test-admin-token"
os.environ["DEMO_API_KEY"] = "sk-demo-test-key-0000000001"
for _var in (
    "REDIS_URL",
    "QDRANT_URL",
    "OPENAI_API_KEY",
    "GEMINI_API_KEY",
    "GROQ_API_KEY",
    "GENERIC_PROVIDER_BASE_URL",
    "GENERIC_PROVIDER_API_KEY",
    "GOOGLE_API_KEY",
    "OTEL_CONSOLE_EXPORTER",
):
    os.environ.pop(_var, None)
os.environ["ALLOW_MOCK_FALLBACK"] = "true"
# Tests are fully in-process; a sandbox proxy env (no_proxy containing
# "[::1]") makes httpx raise InvalidURL when qdrant-client constructs its
# client, and could route provider calls externally. Drop proxy vars.
for _var in list(os.environ):
    if _var.lower().endswith("_proxy"):
        os.environ.pop(_var, None)

# Make `app` importable regardless of the directory pytest is invoked from.
_BACKEND_DIR = str(__import__("pathlib").Path(__file__).resolve().parents[1])
if _BACKEND_DIR not in sys.path:
    sys.path.insert(0, _BACKEND_DIR)

import httpx  # noqa: E402
import pytest  # noqa: E402
import pytest_asyncio  # noqa: E402
from app.config import Settings  # noqa: E402
from app.main import create_app  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

ADMIN_TOKEN = "test-admin-token"
DEMO_KEY = "sk-demo-test-key-0000000001"
ADMIN_HEADERS = {"X-Admin-Token": ADMIN_TOKEN}


def make_settings(tmp_path: Path, **overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "admin_token": ADMIN_TOKEN,
        "demo_api_key": DEMO_KEY,
        "database_url": f"sqlite+aiosqlite:///{tmp_path}/gateway-test.db",
        "redis_url": None,
        "qdrant_url": None,
        "mock_latency_ms": 5,
        "allow_mock_fallback": True,
        "openai_api_key": None,
        "gemini_api_key": None,
        "groq_api_key": None,
        "generic_base_url": None,
        "generic_api_key": None,
    }
    values.update(overrides)
    return Settings(**values)


@pytest_asyncio.fixture
async def gateway(tmp_path: Path) -> AsyncIterator[SimpleNamespace]:
    """Fresh app + async ASGI client; lifespan (DB init + seed) is run."""
    settings = make_settings(tmp_path)
    app = create_app(settings)
    transport = httpx.ASGITransport(app=app)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as client:
            yield SimpleNamespace(
                client=client, app=app, state=app.state.gateway, settings=settings
            )


@pytest.fixture
def client(gateway: SimpleNamespace) -> httpx.AsyncClient:
    return gateway.client


@pytest.fixture
def sync_client(tmp_path: Path) -> Iterator[TestClient]:
    """Fresh app behind Starlette's sync TestClient. Same isolation as `gateway`."""
    app = create_app(make_settings(tmp_path))
    with TestClient(app, base_url="http://testserver") as tc:
        tc.app_ref = app  # type: ignore[attr-defined]
        yield tc


@pytest.fixture
def admin_headers() -> dict[str, str]:
    return dict(ADMIN_HEADERS)


def chat_payload(prompt: str, model: str = "mock-llm", **extra: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
    }
    payload.update(extra)
    return payload


@pytest.fixture
def chat(client: httpx.AsyncClient):  # type: ignore[no-untyped-def]
    """Async helper: POST /v1/chat/completions with sensible defaults."""

    async def _chat(
        prompt: str,
        *,
        model: str = "mock-llm",
        key: str | None = DEMO_KEY,
        headers: dict[str, str] | None = None,
        **body: Any,
    ) -> httpx.Response:
        hdrs: dict[str, str] = {}
        if key is not None:
            hdrs["Authorization"] = f"Bearer {key}"
        if headers:
            hdrs.update(headers)
        return await client.post(
            "/v1/chat/completions", json=chat_payload(prompt, model, **body), headers=hdrs
        )

    return _chat


@pytest.fixture
def make_key(client: httpx.AsyncClient):  # type: ignore[no-untyped-def]
    """Async helper: create an API key via the admin API, return its row
    (including the one-time plaintext ``api_key``)."""

    async def _make_key(
        name: str = "test-key",
        tenant_id: str = "test-tenant",
        rpm_limit: int = 100,
        token_budget_daily: int | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"name": name, "tenant_id": tenant_id, "rpm_limit": rpm_limit}
        if token_budget_daily is not None:
            body["token_budget_daily"] = token_budget_daily
        resp = await client.post("/admin/keys", json=body, headers=ADMIN_HEADERS)
        assert resp.status_code == 200, resp.text
        return resp.json()

    return _make_key

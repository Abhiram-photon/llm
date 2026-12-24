# ruff: noqa: S101  (asserts are the test mechanism)
"""Env-gated integration tests against REAL Postgres/Redis/Qdrant.

Skipped unless REAL_BACKENDS=1 (URLs captured in conftest.REAL_ENV before
the in-process suite clears them). CI runs this file in a separate pytest
invocation with service containers; the default suite stays embedded-only
and hermetic. Nothing here runs against developer machines by accident.
"""

import contextlib
import dataclasses
import uuid

import httpx
import pytest
import pytest_asyncio
from app.cache import QdrantVector, RedisL1
from app.config import Settings
from app.main import create_app
from app.models import Base
from app.ratelimit import RedisRateLimiter
from tests.conftest import REAL_ENV
from tests.unit.test_cache_backends import entry

pytestmark = pytest.mark.skipif(
    REAL_ENV.get("REAL_BACKENDS") != "1"
    or not REAL_ENV.get("DATABASE_URL")
    or not REAL_ENV.get("REDIS_URL")
    or not REAL_ENV.get("QDRANT_URL"),
    reason="real-backend suite is opt-in (REAL_BACKENDS=1 with service URLs)",
)


def _unique(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:12]}"


async def test_redis_l1_and_limiter_against_real_redis() -> None:
    import redis.asyncio as redis_asyncio

    client = redis_asyncio.from_url(REAL_ENV["REDIS_URL"] or "", decode_responses=True)
    try:
        l1 = RedisL1(client)
        e = entry(_unique("real-redis"))
        await l1.put(e)
        got = await l1.get(e.key)
        assert got is not None and got.key == e.key
        assert await l1.purge_prompt_version("v1") >= 1
        assert await l1.get(e.key) is None

        limiter = RedisRateLimiter(client)
        key_id = _unique("real-limiter")
        first = await limiter.pre_check(key_id, 1, 1_000_000, 100.0, 10, 0.01)
        assert first.allowed and first.reservation_id
        assert first.limit is None
        denied = await limiter.pre_check(key_id, 1, 1_000_000, 100.0, 10, 0.01)
        assert not denied.allowed
        assert denied.limit == "rpm"
        await limiter.charge(
            key_id, first.reservation_id or "", first.day, 5, 0.005
        )
    finally:
        await client.aclose()


async def test_qdrant_vector_against_real_qdrant() -> None:
    from qdrant_client import AsyncQdrantClient

    collection = _unique("test-real")
    client = AsyncQdrantClient(url=REAL_ENV["QDRANT_URL"] or "")
    vec = QdrantVector(client, collection, dim=384)
    try:
        e = entry(_unique("real-qdrant"))
        await vec.upsert(e)
        found = await vec.search(e.namespace, e.embedding, 0.99)
        assert found is not None
        assert found[0].key == e.key
        assert found[1] > 0.99
        assert await vec.purge_prompt_version("v1") >= 1
        assert await vec.search(e.namespace, e.embedding, 0.0) is None
    finally:
        with contextlib.suppress(Exception):
            await client.delete_collection(collection)
        await client.aclose()


@pytest_asyncio.fixture
async def real_gateway() -> dict:
    """Full app wired to real Postgres/Redis/Qdrant. Tables are dropped
    before and after so reruns against a reused database stay clean."""
    from sqlalchemy.ext.asyncio import create_async_engine

    db_url = REAL_ENV["DATABASE_URL"] or ""
    if db_url.startswith("postgres://"):
        db_url = "postgresql+asyncpg://" + db_url[len("postgres://") :]
    elif db_url.startswith("postgresql://"):
        db_url = "postgresql+asyncpg://" + db_url[len("postgresql://") :]

    engine = create_async_engine(db_url)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
    await engine.dispose()

    settings = dataclasses.replace(
        Settings.from_env(),
        database_url=db_url,
        redis_url=REAL_ENV["REDIS_URL"],
        qdrant_url=REAL_ENV["QDRANT_URL"],
        qdrant_collection=_unique("semantic-cache-test"),
        admin_token="real-test-admin-token",
        demo_api_key=f"sk-real{_unique('')}",
        mock_latency_ms=5,
    )
    app = create_app(settings)
    lifespan = app.router.lifespan_context(app)
    await lifespan.__aenter__()
    transport = httpx.ASGITransport(app=app)
    client = httpx.AsyncClient(transport=transport, base_url="http://testserver")
    try:
        yield {"client": client, "app": app, "settings": settings}
    finally:
        await client.aclose()
        await lifespan.__aexit__(None, None, None)
        engine = create_async_engine(db_url)
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.drop_all)
        await engine.dispose()
        from qdrant_client import AsyncQdrantClient

        qdrant = AsyncQdrantClient(url=REAL_ENV["QDRANT_URL"] or "")
        with contextlib.suppress(Exception):
            await qdrant.delete_collection(settings.qdrant_collection)
        await qdrant.close()


async def test_full_stack_against_real_services(real_gateway: dict) -> None:
    client: httpx.AsyncClient = real_gateway["client"]
    settings: Settings = real_gateway["settings"]
    uniq = uuid.uuid4().hex[:8]
    headers = {"Authorization": f"Bearer {settings.demo_api_key}"}
    prompt = f"What is the capital of France? Reference {uniq}."
    paraphrase = f"What is the capital city of France? Reference {uniq}."

    def payload(text: str) -> dict:
        return {"model": "mock-llm", "messages": [{"role": "user", "content": text}]}

    miss = await client.post("/v1/chat/completions", json=payload(prompt), headers=headers)
    assert miss.status_code == 200, miss.text
    assert miss.headers["x-cache-status"] == "MISS"
    # L1 is Redis-backed in this wiring.
    hit1 = await client.post("/v1/chat/completions", json=payload(prompt), headers=headers)
    assert hit1.headers["x-cache-status"] == "HIT-L1"
    # L2 is Qdrant-backed.
    hit2 = await client.post(
        "/v1/chat/completions",
        json=payload(paraphrase),
        headers={**headers, "X-Cache-Threshold": "0.80"},
    )
    assert hit2.headers["x-cache-status"] == "HIT-L2", hit2.text

    # Postgres-backed key admin + auth with the freshly created key.
    admin = {"X-Admin-Token": settings.admin_token}
    created = await client.post(
        "/admin/keys",
        json={"name": f"real-{uniq}", "tenant_id": f"real-tenant-{uniq}"},
        headers=admin,
    )
    assert created.status_code == 200, created.text
    new_key = created.json()["api_key"]
    authed = await client.post(
        "/v1/chat/completions",
        json=payload(f"Real backend probe {uniq}?"),
        headers={"Authorization": f"Bearer {new_key}"},
    )
    assert authed.status_code == 200, authed.text
    ready = await client.get("/health/ready")
    assert ready.status_code == 200, ready.text
    assert ready.json()["checks"]["cache_backend"] == "redis"
    assert ready.json()["checks"]["vector_backend"] == "qdrant"

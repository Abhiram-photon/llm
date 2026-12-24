# ruff: noqa: S101  (asserts are the test mechanism)
"""Unit regressions: bounded in-memory caches, Qdrant create race, shared
provider HTTP clients, sanitized provider errors, Gemini URL quoting.
"""

import asyncio
import time
from typing import Any

import app.providers as providers_mod
import httpx
import pytest
from app.cache import CacheEntry, MemoryL1, MemoryVector, QdrantVector
from app.embeddings import hashed_embedding
from app.providers import GeminiProvider, OpenAICompatibleProvider, ProviderError
from app.schemas import Message
from tests.unit.test_cache_backends import entry


def _entry(key: str, prompt: str = "What is the capital of France?") -> CacheEntry:
    base = entry(key=key, prompt=prompt)
    return CacheEntry(
        key=base.key,
        namespace=base.namespace,
        tenant_id=base.tenant_id,
        model=base.model,
        preview=base.preview,
        content=base.content,
        prompt_tokens=base.prompt_tokens,
        completion_tokens=base.completion_tokens,
        provider=base.provider,
        created_at=time.time(),
        ttl_seconds=3600,
        embedding=hashed_embedding(prompt),
    )


async def test_memory_l1_is_bounded() -> None:
    l1 = MemoryL1(max_entries=3)
    for i in range(5):
        await l1.put(_entry(f"k{i}"))
    entries = await l1.list_entries(10)
    assert {e.key for e in entries} == {"k2", "k3", "k4"}
    assert await l1.get("k0") is None


async def test_memory_vector_is_bounded() -> None:
    vec = MemoryVector(max_entries=2)
    prompt = "What is the capital of France?"
    for i in range(4):
        await vec.upsert(_entry(f"v{i}", prompt))
    knobs = await vec.search_candidates("ns-a", hashed_embedding(prompt), 0.0, limit=10)
    assert {e.key for e, _score in knobs} == {"v2", "v3"}


class _SlowQdrantClient:
    """Fake AsyncQdrantClient whose create is slow enough to race."""

    def __init__(self) -> None:
        self.create_calls = 0
        self.upserts = 0

    async def collection_exists(self, name: str) -> bool:
        await asyncio.sleep(0.01)
        return False

    async def create_collection(self, **kwargs: Any) -> None:
        self.create_calls += 1
        await asyncio.sleep(0.01)

    async def upsert(self, **kwargs: Any) -> None:
        self.upserts += 1


async def test_qdrant_ensure_creates_collection_once_under_concurrency() -> None:
    fake = _SlowQdrantClient()
    backend = QdrantVector(fake, "coll", dim=384)
    await asyncio.gather(*(backend.upsert(_entry(f"qc{i}")) for i in range(5)))
    assert fake.create_calls == 1
    assert fake.upserts == 5


def _counting_transport(
    monkeypatch: pytest.MonkeyPatch, handler: Any
) -> dict[str, Any]:
    state: dict[str, Any] = {"constructions": 0, "requests": []}
    real_client = httpx.AsyncClient

    def factory(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        state["constructions"] += 1

        def recording(request: httpx.Request) -> httpx.Response:
            state["requests"].append(request)
            return handler(request)

        kwargs["transport"] = httpx.MockTransport(recording)
        return real_client(*args, **kwargs)

    monkeypatch.setattr(providers_mod.httpx, "AsyncClient", factory)
    return state


def _ok_handler(request: httpx.Request) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "choices": [{"message": {"content": "Paris."}}],
            "usage": {"prompt_tokens": 5, "completion_tokens": 2},
        },
    )


MSGS = [Message(role="user", content="What is the capital of France?")]


async def test_provider_reuses_one_http_client(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _counting_transport(monkeypatch, _ok_handler)
    provider = OpenAICompatibleProvider("openai", "https://api.openai.com/v1", "test-key")
    await provider.complete("gpt-4o-mini", MSGS, 0.7, None)
    await provider.complete("gpt-4o-mini", MSGS, 0.7, None)
    assert seen["constructions"] == 1
    await provider.aclose()
    await provider.complete("gpt-4o-mini", MSGS, 0.7, None)
    assert seen["constructions"] == 2
    await provider.aclose()


async def test_provider_malformed_upstream_is_sanitized(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"unexpected": True})

    _counting_transport(monkeypatch, handler)
    provider = OpenAICompatibleProvider("openai", "https://api.openai.com/v1", "test-key")
    with pytest.raises(ProviderError) as exc:
        await provider.complete("gpt-4o-mini", MSGS, 0.7, None)
    assert str(exc.value) == "openai returned an invalid response"
    await provider.aclose()


async def test_provider_transport_error_is_sanitized(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused at 10.0.0.5:443", request=request)

    _counting_transport(monkeypatch, handler)
    provider = OpenAICompatibleProvider("openai", "https://api.openai.com/v1", "test-key")
    with pytest.raises(ProviderError) as exc:
        await provider.complete("gpt-4o-mini", MSGS, 0.7, None)
    assert str(exc.value) == "openai request failed"
    assert "10.0.0.5" not in str(exc.value)
    await provider.aclose()


async def test_gemini_model_is_url_quoted(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _counting_transport(
        monkeypatch,
        lambda request: httpx.Response(
            200,
            json={
                "candidates": [{"content": {"parts": [{"text": "Paris."}]}}],
                "usageMetadata": {"promptTokenCount": 5, "candidatesTokenCount": 2},
            },
        ),
    )
    provider = GeminiProvider("test-key")
    result = await provider.complete("gemini-x?evil=1#frag", MSGS, 0.7, None)
    assert result.content == "Paris."
    url = seen["requests"][0].url
    assert len(url.params) == 0
    assert "gemini-x%3Fevil%3D1%23frag" in str(url)
    await provider.aclose()

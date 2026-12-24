# ruff: noqa: S101  (asserts are the test mechanism)
import time
from types import SimpleNamespace
from typing import Any

from app.cache import (
    CacheEntry,
    CompositeCache,
    MemoryL1,
    MemoryVector,
    QdrantVector,
    RedisL1,
)
from app.embeddings import hashed_embedding


def entry(
    key: str = "k1",
    tenant: str = "tenant-a",
    namespace: str = "ns-a",
    prompt: str = "What is the capital of France?",
    created_at: float | None = None,
    ttl: int = 3600,
) -> CacheEntry:
    return CacheEntry(
        key=key,
        namespace=namespace,
        tenant_id=tenant,
        model="mock-llm",
        preview=prompt[:120],
        content=f"Mock response to: {prompt}",
        prompt_tokens=10,
        completion_tokens=12,
        provider="mock",
        created_at=time.time() if created_at is None else created_at,
        ttl_seconds=ttl,
        embedding=hashed_embedding(prompt),
    )


def test_entry_expiry_and_json_roundtrip() -> None:
    e = entry(created_at=1000.0, ttl=60)
    assert e.expires_at == 1060.0
    assert e.alive(1059.0) is True
    assert e.alive(1060.0) is False
    assert CacheEntry.from_json(e.to_json()) == e


async def test_memory_l1_put_get_purge_health() -> None:
    l1 = MemoryL1()
    assert await l1.health() is True
    assert await l1.get("missing") is None
    await l1.put(entry("k1", tenant="a"))
    await l1.put(entry("k2", tenant="b"))
    assert (await l1.get("k1")).tenant_id == "a"  # type: ignore[union-attr]
    assert await l1.purge("a") == 1
    assert await l1.get("k1") is None
    assert await l1.get("k2") is not None
    assert await l1.purge(None) == 1
    assert await l1.list_entries(10) == []


async def test_memory_l1_expired_entry_evicted() -> None:
    l1 = MemoryL1()
    await l1.put(entry("old", created_at=time.time() - 7200, ttl=60))
    assert await l1.get("old") is None
    assert await l1.list_entries(10) == []


async def test_memory_l1_list_newest_first_with_limit() -> None:
    l1 = MemoryL1()
    now = time.time()
    await l1.put(entry("k1", created_at=now - 30))
    await l1.put(entry("k2", created_at=now - 10))
    await l1.put(entry("k3", created_at=now - 20))
    assert [e.key for e in await l1.list_entries(2)] == ["k2", "k3"]


async def test_memory_vector_search_threshold_namespace_expiry() -> None:
    vec = MemoryVector()
    assert await vec.health() is True
    await vec.upsert(entry("k1", namespace="ns-a"))
    await vec.upsert(entry("k2", namespace="ns-b", prompt="How do I bake bread?"))
    query = hashed_embedding("What is the capital city of France?")
    found = await vec.search("ns-a", query, 0.80)
    assert found is not None
    assert found[0].key == "k1"
    assert found[1] >= 0.80
    # same query, other namespace / too-high threshold -> no hit
    assert await vec.search("ns-b", query, 0.80) is None
    assert await vec.search("ns-a", query, 0.99) is None
    # expired entries are skipped and evicted
    await vec.upsert(entry("k3", namespace="ns-a", created_at=time.time() - 7200, ttl=60))
    found = await vec.search("ns-a", hashed_embedding("What is the capital of France?"), 0.5)
    assert found is not None and found[0].key == "k1"
    assert await vec.purge("tenant-a") == 2  # k1 + k2 (k3 already evicted)
    assert await vec.purge(None) == 0


async def test_composite_cache_delegates() -> None:
    cache = CompositeCache(MemoryL1(), MemoryVector(), "memory", "memory")
    e = entry("k1")
    await cache.put(e)
    assert await cache.get_l1("k1") == e
    found = await cache.search_l2("ns-a", e.embedding, 0.9)
    assert found is not None and found[0].key == "k1"
    assert [x.key for x in await cache.list_entries(5)] == ["k1"]
    assert await cache.purge(None) == 1
    assert await cache.get_l1("k1") is None


# --- Redis L1 against an in-memory fake -------------------------------------

class FakeRedis:
    def __init__(self) -> None:
        self.store: dict[str, str] = {}

    async def get(self, key: str) -> str | None:
        return self.store.get(key)

    async def set(self, key: str, value: str, ex: int | None = None) -> None:
        self.store[key] = value

    async def delete(self, key: str) -> int:
        return 1 if self.store.pop(key, None) is not None else 0

    async def ping(self) -> bool:
        return True

    async def scan_iter(self, match: str = "*", count: int = 100):  # type: ignore[no-untyped-def]
        prefix = match.rstrip("*")
        for key in list(self.store):
            if key.startswith(prefix):
                yield key


async def test_redis_l1_roundtrip_list_purge_health() -> None:
    fake = FakeRedis()
    l1 = RedisL1(fake)  # type: ignore[arg-type]
    assert await l1.health() is True
    assert await l1.get("nope") is None
    await l1.put(entry("k1", tenant="a"))
    await l1.put(entry("k2", tenant="b"))
    assert (await l1.get("k1")).tenant_id == "a"  # type: ignore[union-attr]
    assert {e.key for e in await l1.list_entries(10)} == {"k1", "k2"}
    assert await l1.purge("a") == 1
    assert await l1.get("k1") is None
    assert await l1.purge(None) == 1
    assert await l1.list_entries(10) == []


async def test_redis_l1_expired_and_bytes_payload() -> None:
    fake = FakeRedis()
    l1 = RedisL1(fake)  # type: ignore[arg-type]
    expired = entry("old", created_at=time.time() - 7200, ttl=60)
    fake.store["l1:old"] = expired.to_json()
    assert await l1.get("old") is None
    assert await l1.list_entries(10) == []
    # bytes payloads (decode_responses=False clients) are handled
    fake.store["l1:k9"] = entry("k9").to_json().encode()  # type: ignore[assignment]
    assert (await l1.get("k9")).key == "k9"  # type: ignore[union-attr]


# --- Qdrant vector against a fake client -------------------------------------

class FakeQdrant:
    def __init__(self) -> None:
        self.collections: set[str] = set()
        self.points: dict[str, Any] = {}
        self.deleted_collections: list[str] = []
        self.deleted_selectors: list[Any] = []

    async def collection_exists(self, name: str) -> bool:
        return name in self.collections

    async def create_collection(self, collection_name: str, vectors_config: Any) -> None:
        self.collections.add(collection_name)

    async def upsert(self, collection_name: str, points: list[Any]) -> None:
        for p in points:
            self.points[str(p.id)] = p

    async def query_points(self, **kwargs: Any) -> Any:
        threshold = kwargs.get("score_threshold", 0.0)
        pts = [
            SimpleNamespace(payload=p.payload, score=0.91)
            for p in self.points.values()
            if 0.91 >= threshold
        ]
        return SimpleNamespace(points=pts[: kwargs.get("limit", 1)])

    async def delete(self, collection_name: str, points_selector: Any) -> None:
        self.deleted_selectors.append(points_selector)

    async def delete_collection(self, name: str) -> None:
        self.deleted_collections.append(name)
        self.collections.discard(name)
        self.points.clear()


async def test_qdrant_vector_upsert_search_purge_health() -> None:
    fake = FakeQdrant()
    vec = QdrantVector(fake, "semantic_cache", 384)  # type: ignore[arg-type]
    assert await vec.health() is True
    e = entry("k1")
    await vec.upsert(e)
    found = await vec.search("ns-a", e.embedding, 0.80)
    assert found is not None
    assert found[0].key == "k1"
    assert found[1] == 0.91
    # threshold above the stored score -> no points
    assert await vec.search("ns-a", e.embedding, 0.99) is None
    # tenant purge uses a filter selector; full purge recreates collection
    assert await vec.purge("tenant-a") == 0
    assert len(fake.deleted_selectors) == 1
    assert await vec.purge(None) == 0
    assert fake.deleted_collections == ["semantic_cache"]
    assert "semantic_cache" in fake.collections  # re-ensured


async def test_qdrant_vector_expired_entry_not_returned() -> None:
    fake = FakeQdrant()
    vec = QdrantVector(fake, "c", 384)  # type: ignore[arg-type]
    await vec.upsert(entry("old", created_at=time.time() - 7200, ttl=60))
    assert await vec.search("ns-a", [0.0] * 384, 0.5) is None


async def test_redis_l1_list_limit_and_ghost_key_purge() -> None:
    fake = FakeRedis()
    l1 = RedisL1(fake)  # type: ignore[arg-type]
    for i in range(6):
        await l1.put(entry(f"k{i}", tenant="a"))
    # list stops scanning once it has limit*4 candidates
    assert len(await l1.list_entries(1)) == 1
    # a key that vanishes between SCAN and GET is skipped during purge
    fake.store["l1:ghost"] = None  # type: ignore[assignment]
    assert await l1.purge("a") == 6
    assert await l1.purge("a") == 0

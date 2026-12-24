import asyncio
import json
import time
import uuid
from dataclasses import asdict, dataclass
from typing import Any, Protocol

from app.embeddings import cosine


@dataclass
class CacheEntry:
    key: str
    namespace: str
    tenant_id: str
    model: str
    preview: str
    content: str
    prompt_tokens: int
    completion_tokens: int
    provider: str
    created_at: float
    ttl_seconds: int
    embedding: list[float]
    prompt_version: str = "v1"
    # Full non-system prompt text, kept so the L2 guard can compare
    # numbers/entities/intent against the incoming prompt (preview is
    # truncated for display).  Entries written before this field exist
    # deserialize with "" and the guard falls back to preview.
    prompt_text: str = ""

    @property
    def expires_at(self) -> float:
        return self.created_at + self.ttl_seconds

    def alive(self, now: float | None = None) -> bool:
        return (now or time.time()) < self.expires_at

    def to_json(self) -> str:
        return json.dumps(asdict(self))

    @classmethod
    def from_json(cls, raw: str) -> "CacheEntry":
        data: dict[str, Any] = json.loads(raw)
        known = {f for f in cls.__dataclass_fields__}
        return cls(**{k: v for k, v in data.items() if k in known})


class L1Backend(Protocol):
    async def get(self, key: str) -> CacheEntry | None: ...
    async def put(self, entry: CacheEntry) -> None: ...
    async def list_entries(self, limit: int) -> list[CacheEntry]: ...
    async def purge(self, tenant_id: str | None) -> int: ...
    async def purge_prompt_version(self, prompt_version: str) -> int: ...
    async def health(self) -> bool: ...


class VectorBackend(Protocol):
    async def upsert(self, entry: CacheEntry) -> None: ...
    async def search(
        self, namespace: str, vector: list[float], threshold: float
    ) -> tuple[CacheEntry, float] | None: ...
    async def search_candidates(
        self, namespace: str, vector: list[float], threshold: float, limit: int = 5
    ) -> list[tuple[CacheEntry, float]]: ...
    async def purge(self, tenant_id: str | None) -> int: ...
    async def purge_prompt_version(self, prompt_version: str) -> int: ...
    async def health(self) -> bool: ...


class MemoryL1:
    def __init__(self, max_entries: int = 10_000) -> None:
        self._data: dict[str, CacheEntry] = {}
        self._lock = asyncio.Lock()
        self._max_entries = max(1, max_entries)

    async def get(self, key: str) -> CacheEntry | None:
        async with self._lock:
            entry = self._data.get(key)
            if entry is None:
                return None
            if not entry.alive():
                del self._data[key]
                return None
            return entry

    async def put(self, entry: CacheEntry) -> None:
        async with self._lock:
            self._data[entry.key] = entry
            # Embedded mode has no Redis TTL eviction; bound the dict so a
            # long-running process cannot grow it without limit. Dict
            # order is insertion order, so this evicts the oldest first.
            while len(self._data) > self._max_entries:
                self._data.pop(next(iter(self._data)))

    async def list_entries(self, limit: int) -> list[CacheEntry]:
        async with self._lock:
            now = time.time()
            alive = [e for e in self._data.values() if e.alive(now)]
            alive.sort(key=lambda e: e.created_at, reverse=True)
            return alive[:limit]

    async def purge(self, tenant_id: str | None) -> int:
        async with self._lock:
            keys = [
                k for k, e in self._data.items()
                if tenant_id is None or e.tenant_id == tenant_id
            ]
            for k in keys:
                del self._data[k]
            return len(keys)

    async def purge_prompt_version(self, prompt_version: str) -> int:
        async with self._lock:
            keys = [
                k for k, e in self._data.items()
                if e.prompt_version == prompt_version
            ]
            for k in keys:
                del self._data[k]
            return len(keys)

    async def health(self) -> bool:
        return True


class MemoryVector:
    def __init__(self, max_entries: int = 10_000) -> None:
        self._data: dict[str, CacheEntry] = {}
        self._lock = asyncio.Lock()
        self._max_entries = max(1, max_entries)

    async def upsert(self, entry: CacheEntry) -> None:
        async with self._lock:
            self._data[entry.key] = entry
            while len(self._data) > self._max_entries:
                self._data.pop(next(iter(self._data)))

    async def search(
        self, namespace: str, vector: list[float], threshold: float
    ) -> tuple[CacheEntry, float] | None:
        candidates = await self.search_candidates(namespace, vector, threshold, limit=1)
        return candidates[0] if candidates else None

    async def search_candidates(
        self, namespace: str, vector: list[float], threshold: float, limit: int = 5
    ) -> list[tuple[CacheEntry, float]]:
        async with self._lock:
            now = time.time()
            scored: list[tuple[CacheEntry, float]] = []
            expired: list[str] = []
            for entry in self._data.values():
                if not entry.alive(now):
                    expired.append(entry.key)
                    continue
                if entry.namespace != namespace:
                    continue
                sim = cosine(vector, entry.embedding)
                if sim >= threshold:
                    scored.append((entry, sim))
            for k in expired:
                self._data.pop(k, None)
            scored.sort(key=lambda pair: pair[1], reverse=True)
            return scored[:limit]

    async def purge(self, tenant_id: str | None) -> int:
        async with self._lock:
            keys = [
                k for k, e in self._data.items()
                if tenant_id is None or e.tenant_id == tenant_id
            ]
            for k in keys:
                del self._data[k]
            return len(keys)

    async def purge_prompt_version(self, prompt_version: str) -> int:
        async with self._lock:
            keys = [
                k for k, e in self._data.items()
                if e.prompt_version == prompt_version
            ]
            for k in keys:
                del self._data[k]
            return len(keys)

    async def health(self) -> bool:
        return True


class RedisL1:
    """L1 in Redis: key -> JSON entry with native TTL."""

    def __init__(self, client: Any) -> None:
        self._r = client

    async def get(self, key: str) -> CacheEntry | None:
        raw = await self._r.get(f"l1:{key}")
        if raw is None:
            return None
        entry = CacheEntry.from_json(raw if isinstance(raw, str) else raw.decode())
        return entry if entry.alive() else None

    async def put(self, entry: CacheEntry) -> None:
        await self._r.set(f"l1:{entry.key}", entry.to_json(), ex=max(1, entry.ttl_seconds))

    async def list_entries(self, limit: int) -> list[CacheEntry]:
        entries: list[CacheEntry] = []
        async for raw_key in self._r.scan_iter(match="l1:*", count=100):
            raw = await self._r.get(raw_key)
            if raw is not None:
                entry = CacheEntry.from_json(raw if isinstance(raw, str) else raw.decode())
                if entry.alive():
                    entries.append(entry)
            if len(entries) >= limit * 4:
                break
        entries.sort(key=lambda e: e.created_at, reverse=True)
        return entries[:limit]

    async def purge(self, tenant_id: str | None) -> int:
        count = 0
        async for raw_key in self._r.scan_iter(match="l1:*", count=100):
            if tenant_id is not None:
                raw = await self._r.get(raw_key)
                if raw is None:
                    continue
                entry = CacheEntry.from_json(raw if isinstance(raw, str) else raw.decode())
                if entry.tenant_id != tenant_id:
                    continue
            count += int(await self._r.delete(raw_key))
        return count

    async def purge_prompt_version(self, prompt_version: str) -> int:
        count = 0
        async for raw_key in self._r.scan_iter(match="l1:*", count=100):
            raw = await self._r.get(raw_key)
            if raw is None:
                continue
            entry = CacheEntry.from_json(raw if isinstance(raw, str) else raw.decode())
            if entry.prompt_version != prompt_version:
                continue
            count += int(await self._r.delete(raw_key))
        return count

    async def health(self) -> bool:
        return bool(await self._r.ping())


class QdrantVector:
    """L2 in Qdrant: cosine search filtered by namespace payload."""

    def __init__(self, client: Any, collection: str, dim: int) -> None:
        self._c = client
        self._collection = collection
        self._dim = dim
        self._ready = False
        self._ensure_lock = asyncio.Lock()

    async def _ensure(self) -> None:
        if self._ready:
            return
        # Concurrent first requests must not race create_collection.
        async with self._ensure_lock:
            if self._ready:
                return
            from qdrant_client import models as qm

            exists = await self._c.collection_exists(self._collection)
            if not exists:
                await self._c.create_collection(
                    collection_name=self._collection,
                    vectors_config=qm.VectorParams(
                        size=self._dim, distance=qm.Distance.COSINE
                    ),
                )
            self._ready = True

    async def upsert(self, entry: CacheEntry) -> None:
        from qdrant_client import models as qm

        await self._ensure()
        point_id = str(uuid.uuid5(uuid.NAMESPACE_URL, entry.key))
        await self._c.upsert(
            collection_name=self._collection,
            points=[
                qm.PointStruct(
                    id=point_id,
                    vector=entry.embedding,
                    payload={"entry": entry.to_json(), "namespace": entry.namespace,
                             "tenant_id": entry.tenant_id,
                             "prompt_version": entry.prompt_version},
                )
            ],
        )

    async def search(
        self, namespace: str, vector: list[float], threshold: float
    ) -> tuple[CacheEntry, float] | None:
        candidates = await self.search_candidates(namespace, vector, threshold, limit=1)
        return candidates[0] if candidates else None

    async def search_candidates(
        self, namespace: str, vector: list[float], threshold: float, limit: int = 5
    ) -> list[tuple[CacheEntry, float]]:
        from qdrant_client import models as qm

        await self._ensure()
        result = await self._c.query_points(
            collection_name=self._collection,
            query=vector,
            query_filter=qm.Filter(
                must=[qm.FieldCondition(key="namespace", match=qm.MatchValue(value=namespace))]
            ),
            limit=limit,
            score_threshold=threshold,
        )
        candidates: list[tuple[CacheEntry, float]] = []
        for point in result.points:
            payload = point.payload or {}
            entry = CacheEntry.from_json(str(payload["entry"]))
            if entry.alive():
                candidates.append((entry, float(point.score)))
        return candidates

    async def purge(self, tenant_id: str | None) -> int:
        from qdrant_client import models as qm

        await self._ensure()
        if tenant_id is None:
            await self._c.delete_collection(self._collection)
            self._ready = False
            await self._ensure()
            return 0
        await self._c.delete(
            collection_name=self._collection,
            points_selector=qm.FilterSelector(
                filter=qm.Filter(
                    must=[qm.FieldCondition(
                        key="tenant_id", match=qm.MatchValue(value=tenant_id))]
                )
            ),
        )
        return 0

    async def purge_prompt_version(self, prompt_version: str) -> int:
        from qdrant_client import models as qm

        await self._ensure()
        selector_filter = qm.Filter(
            must=[qm.FieldCondition(
                key="prompt_version", match=qm.MatchValue(value=prompt_version))]
        )
        count = 0
        counter = getattr(self._c, "count", None)
        if counter is not None:
            counted = await counter(
                collection_name=self._collection,
                count_filter=selector_filter,
                exact=True,
            )
            count = int(counted.count)
        await self._c.delete(
            collection_name=self._collection,
            points_selector=qm.FilterSelector(filter=selector_filter),
        )
        return count

    async def health(self) -> bool:
        await self._ensure()
        return True


class CompositeCache:
    def __init__(self, l1: L1Backend, vector: VectorBackend, l1_name: str, l2_name: str) -> None:
        self.l1 = l1
        self.vector = vector
        self.l1_name = l1_name
        self.l2_name = l2_name

    async def get_l1(self, key: str) -> CacheEntry | None:
        return await self.l1.get(key)

    async def search_l2(
        self, namespace: str, vector: list[float], threshold: float
    ) -> tuple[CacheEntry, float] | None:
        return await self.vector.search(namespace, vector, threshold)

    async def search_l2_candidates(
        self, namespace: str, vector: list[float], threshold: float, limit: int = 5
    ) -> list[tuple[CacheEntry, float]]:
        return await self.vector.search_candidates(namespace, vector, threshold, limit)

    async def put(self, entry: CacheEntry) -> None:
        await self.l1.put(entry)
        await self.vector.upsert(entry)

    async def list_entries(self, limit: int) -> list[CacheEntry]:
        return await self.l1.list_entries(limit)

    async def purge(self, tenant_id: str | None) -> int:
        count = await self.l1.purge(tenant_id)
        await self.vector.purge(tenant_id)
        return count

    async def purge_prompt_version(self, prompt_version: str) -> int:
        # L1 and L2 normally hold the same entries; report the larger
        # count so an entry that only survived in one tier still counts.
        l1_count = await self.l1.purge_prompt_version(prompt_version)
        vector_count = await self.vector.purge_prompt_version(prompt_version)
        return max(l1_count, vector_count)

import asyncio
import uuid
from typing import Any

import structlog
from sqlalchemy import event, inspect, select, text
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app import metrics
from app.auth import hash_key
from app.cache import (
    CompositeCache,
    MemoryL1,
    MemoryVector,
    QdrantVector,
    RedisL1,
)
from app.circuit import CircuitBreaker
from app.config import Settings
from app.embeddings import EmbeddingService
from app.models import ApiKey, Base, Tenant, UsageLog
from app.providers import (
    GeminiProvider,
    MockProvider,
    OpenAICompatibleProvider,
    Provider,
)
from app.ratelimit import MemoryRateLimiter, RateLimiter, RedisRateLimiter

log: Any = structlog.get_logger("gateway")

PROVIDER_ORDER = ["mock", "openai", "gemini", "groq", "generic"]


class GatewayState:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.engine: AsyncEngine = create_async_engine(settings.database_url)
        if settings.database_url.startswith("sqlite"):
            @event.listens_for(self.engine.sync_engine, "connect")
            def _sqlite_pragmas(dbapi_conn: Any, _record: Any) -> None:
                cursor = dbapi_conn.cursor()
                cursor.execute("PRAGMA journal_mode=WAL")
                cursor.execute("PRAGMA synchronous=NORMAL")
                cursor.execute("PRAGMA busy_timeout=5000")
                cursor.close()
        self.session_factory: async_sessionmaker[AsyncSession] = async_sessionmaker(
            self.engine, expire_on_commit=False
        )
        self.embeddings = EmbeddingService(settings.embedding_dim)
        self.providers: dict[str, Provider] = {
            "mock": MockProvider(settings.mock_latency_ms),
            "openai": OpenAICompatibleProvider(
                "openai", "https://api.openai.com/v1", settings.openai_api_key
            ),
            "gemini": GeminiProvider(settings.gemini_api_key),
            "groq": OpenAICompatibleProvider(
                "groq", "https://api.groq.com/openai/v1", settings.groq_api_key
            ),
            "generic": OpenAICompatibleProvider(
                "generic", settings.generic_base_url or "http://localhost:11434/v1",
                settings.generic_api_key,
            ),
        }
        self.circuits: dict[str, CircuitBreaker] = {
            name: CircuitBreaker(name) for name in PROVIDER_ORDER
        }
        self._redis: Any = None
        if settings.redis_url:
            import redis.asyncio as redis_asyncio

            self._redis = redis_asyncio.from_url(settings.redis_url, decode_responses=True)
        l1: Any = RedisL1(self._redis) if self._redis is not None else MemoryL1()
        self._qdrant: Any = None
        if settings.qdrant_url:
            from qdrant_client import AsyncQdrantClient

            self._qdrant = AsyncQdrantClient(url=settings.qdrant_url)
            vector: Any = QdrantVector(
                self._qdrant, settings.qdrant_collection, settings.embedding_dim
            )
            l2_name = "qdrant"
        else:
            vector = MemoryVector()
            l2_name = "memory"
        self.cache = CompositeCache(
            l1, vector, "redis" if self._redis is not None else "memory", l2_name
        )
        self.rate_limiter: RateLimiter = (
            RedisRateLimiter(self._redis) if self._redis is not None else MemoryRateLimiter()
        )
        # Hot-path isolation: chat requests only enqueue usage/audit rows
        # (put_nowait); a background worker performs the DB inserts.
        # Overflow policy: drop the newest row, increment
        # audit_dropped_total, log a warning -- the request path never
        # blocks on audit persistence.
        self.audit_queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(
            maxsize=max(1, settings.audit_queue_size)
        )
        self._audit_worker: asyncio.Task[None] | None = None
        # Tokens in queued-but-not-yet-inserted rows, per api key, so the
        # daily token budget check stays exact without awaiting inserts.
        self.pending_tokens: dict[str, int] = {}
        self._audit_inflight = 0  # enqueued but not yet inserted

    async def init_db_and_seed(self) -> None:
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
            await conn.run_sync(self._ensure_rate_limit_columns)
        async with self.session_factory() as session:
            existing = (await session.execute(select(ApiKey).limit(1))).scalar_one_or_none()
            if existing is not None:
                return
            tenant = await session.get(Tenant, "demo")
            if tenant is None:
                session.add(Tenant(id="demo", name="demo"))
                await session.flush()
            session.add(
                ApiKey(
                    id=str(uuid.uuid4()),
                    name="demo",
                    tenant_id="demo",
                    key_hash=hash_key(self.settings.demo_api_key),
                    key_prefix=self.settings.demo_api_key[:12],
                    rpm_limit=120,
                    tpm_limit=1000000,
                    token_budget_daily=1000000,
                    daily_usd_budget=100.0,
                    revoked=False,
                )
            )
            await session.commit()

    @staticmethod
    def _ensure_rate_limit_columns(sync_conn: Any) -> None:
        """Add 0002 columns to pre-existing DBs (create_all never alters).

        Alembic migration 0002 is the canonical path for managed
        deployments; this keeps embedded/sqlite upgrades working.
        """
        columns = {c["name"] for c in inspect(sync_conn).get_columns("api_keys")}
        if "tpm_limit" not in columns:
            sync_conn.execute(text(
                "ALTER TABLE api_keys ADD COLUMN tpm_limit INTEGER "
                "NOT NULL DEFAULT 100000"
            ))
        if "daily_usd_budget" not in columns:
            sync_conn.execute(text(
                "ALTER TABLE api_keys ADD COLUMN daily_usd_budget FLOAT "
                "NOT NULL DEFAULT 10.0"
            ))

    def enqueue_audit(self, row: dict[str, Any]) -> bool:
        """Enqueue a usage/audit row without awaiting the DB insert."""
        if self._audit_worker is None or self._audit_worker.done():
            self._audit_worker = asyncio.create_task(self._audit_worker_loop())
        try:
            self.audit_queue.put_nowait(row)
        except asyncio.QueueFull:
            metrics.AUDIT_DROPPED.inc()
            log.warning(
                "audit_row_dropped_queue_full",
                queue_size=self.audit_queue.maxsize,
                request_id=row.get("request_id"),
            )
            return False
        self._audit_inflight += 1
        key_id = str(row.get("api_key_id", ""))
        self.pending_tokens[key_id] = self.pending_tokens.get(key_id, 0) + int(
            row.get("prompt_tokens", 0)
        ) + int(row.get("completion_tokens", 0))
        metrics.AUDIT_QUEUE_DEPTH.set(self.audit_queue.qsize())
        return True

    async def _audit_worker_loop(self) -> None:
        while True:
            row = await self.audit_queue.get()
            try:
                async with self.session_factory() as session:
                    session.add(UsageLog(**row))
                    await session.commit()
            except Exception as exc:  # audit must never break requests
                log.warning("audit_write_failed", error=str(exc))
            finally:
                self._audit_inflight -= 1
                key_id = str(row.get("api_key_id", ""))
                remaining = self.pending_tokens.get(key_id, 0) - int(
                    row.get("prompt_tokens", 0)
                ) - int(row.get("completion_tokens", 0))
                if remaining > 0:
                    self.pending_tokens[key_id] = remaining
                else:
                    self.pending_tokens.pop(key_id, None)
                self.audit_queue.task_done()
                metrics.AUDIT_QUEUE_DEPTH.set(self.audit_queue.qsize())

    async def flush_audit(self, wait_seconds: float = 2.0) -> None:
        """Bounded drain for admin reads (read-your-writes).

        The chat path never awaits inserts; analytics/audit endpoints
        may wait briefly for the queue to empty so operators see the
        requests that just completed.  On timeout they read whatever
        has landed -- depth is visible in /health/ready.
        """
        # qsize()==0 is not enough: the worker may hold a row whose
        # insert has not committed yet, hence the in-flight counter.
        loop = asyncio.get_running_loop()
        deadline = loop.time() + wait_seconds
        while self._audit_inflight > 0:
            if loop.time() >= deadline:
                log.warning(
                    "audit_flush_timeout", pending=self.audit_queue.qsize()
                )
                return
            await asyncio.sleep(0.005)

    def start_audit_worker(self) -> None:
        if self._audit_worker is None or self._audit_worker.done():
            self._audit_worker = asyncio.create_task(self._audit_worker_loop())

    async def close(self) -> None:
        # Graceful flush: drain queued audit rows with a timeout before
        # closing connections; anything left is logged, not silently lost
        # track of.
        if self._audit_worker is not None and not self._audit_worker.done():
            await self.flush_audit(wait_seconds=5.0)
            self._audit_worker.cancel()
            try:
                await self._audit_worker
            except asyncio.CancelledError:
                pass
            self._audit_worker = None
        metrics.AUDIT_QUEUE_DEPTH.set(0)
        for provider in self.providers.values():
            aclose = getattr(provider, "aclose", None)
            if aclose is not None:
                await aclose()
        if self._qdrant is not None:
            # AsyncQdrantClient exposes close() (not aclose()) in 1.x.
            qdrant_close = getattr(self._qdrant, "aclose", None) or getattr(
                self._qdrant, "close", None
            )
            if qdrant_close is not None:
                await qdrant_close()
        if self._redis is not None:
            await self._redis.aclose()
        await self.engine.dispose()

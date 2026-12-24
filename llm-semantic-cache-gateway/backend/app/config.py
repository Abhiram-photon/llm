import os
from dataclasses import dataclass


def _bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class Settings:
    admin_token: str = "dev-admin-token"
    demo_api_key: str = "sk-demo-local-key-0001"
    database_url: str = "sqlite+aiosqlite:///./gateway.db"
    redis_url: str | None = None
    qdrant_url: str | None = None
    qdrant_collection: str = "semantic_cache"
    cache_ttl_seconds: int = 3600
    cache_threshold: float = 0.94
    mock_latency_ms: int = 120
    allow_mock_fallback: bool = True
    openai_api_key: str | None = None
    gemini_api_key: str | None = None
    groq_api_key: str | None = None
    generic_base_url: str | None = None
    generic_api_key: str | None = None
    embedding_dim: int = 384
    audit_queue_size: int = 1000
    otel_console: bool = False

    @classmethod
    def from_env(cls) -> "Settings":
        db = os.getenv("DATABASE_URL") or "sqlite+aiosqlite:///./gateway.db"
        if db.startswith("postgres://"):
            db = "postgresql+asyncpg://" + db[len("postgres://") :]
        elif db.startswith("postgresql://"):
            db = "postgresql+asyncpg://" + db[len("postgresql://") :]
        elif db.startswith("sqlite://"):
            db = "sqlite+aiosqlite://" + db[len("sqlite://") :]
        return cls(
            admin_token=os.getenv("ADMIN_TOKEN", "dev-admin-token"),
            demo_api_key=os.getenv("DEMO_API_KEY", "sk-demo-local-key-0001"),
            database_url=db,
            redis_url=os.getenv("REDIS_URL") or None,
            qdrant_url=os.getenv("QDRANT_URL") or None,
            qdrant_collection=os.getenv("QDRANT_COLLECTION", "semantic_cache"),
            cache_ttl_seconds=int(os.getenv("CACHE_TTL_SECONDS", "3600")),
            cache_threshold=float(os.getenv("CACHE_THRESHOLD", "0.94")),
            mock_latency_ms=int(os.getenv("MOCK_LATENCY_MS", "120")),
            allow_mock_fallback=_bool("ALLOW_MOCK_FALLBACK", True),
            openai_api_key=os.getenv("OPENAI_API_KEY") or None,
            gemini_api_key=os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY") or None,
            groq_api_key=os.getenv("GROQ_API_KEY") or None,
            generic_base_url=os.getenv("GENERIC_PROVIDER_BASE_URL") or None,
            generic_api_key=os.getenv("GENERIC_PROVIDER_API_KEY") or None,
            audit_queue_size=max(1, int(os.getenv("AUDIT_QUEUE_SIZE", "1000"))),
            otel_console=_bool("OTEL_CONSOLE_EXPORTER", False),
        )

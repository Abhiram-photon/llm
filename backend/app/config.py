import os
from dataclasses import dataclass


def _bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _int_env(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None:
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise ValueError(f"invalid integer for {name}: {raw!r}") from exc


def _float_env(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None:
        return default
    try:
        return float(raw)
    except ValueError as exc:
        raise ValueError(f"invalid number for {name}: {raw!r}") from exc


# Local-development default. Production deployments must set CORS_ORIGINS
# to the console's actual origin(s); "*" is never accepted implicitly.
DEFAULT_CORS_ORIGINS = "http://localhost:3000,http://127.0.0.1:3000"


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
    cors_origins: str = DEFAULT_CORS_ORIGINS

    @property
    def cors_origin_list(self) -> list[str]:
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]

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
            cache_ttl_seconds=_int_env("CACHE_TTL_SECONDS", 3600),
            cache_threshold=_float_env("CACHE_THRESHOLD", 0.94),
            mock_latency_ms=_int_env("MOCK_LATENCY_MS", 120),
            allow_mock_fallback=_bool("ALLOW_MOCK_FALLBACK", True),
            openai_api_key=os.getenv("OPENAI_API_KEY") or None,
            gemini_api_key=os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY") or None,
            groq_api_key=os.getenv("GROQ_API_KEY") or None,
            generic_base_url=os.getenv("GENERIC_PROVIDER_BASE_URL") or None,
            generic_api_key=os.getenv("GENERIC_PROVIDER_API_KEY") or None,
            audit_queue_size=max(1, _int_env("AUDIT_QUEUE_SIZE", 1000)),
            otel_console=_bool("OTEL_CONSOLE_EXPORTER", False),
            cors_origins=os.getenv("CORS_ORIGINS") or DEFAULT_CORS_ORIGINS,
        )

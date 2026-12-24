# ruff: noqa: S101  (asserts are the test mechanism)
import pytest

from app import metrics
from app.config import Settings, _bool
from app.models import utcnow
from app.state import GatewayState
from app.telemetry import setup_telemetry


def test_bool_env_parsing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("X_FLAG", raising=False)
    assert _bool("X_FLAG", True) is True
    assert _bool("X_FLAG", False) is False
    for raw, expected in [("true", True), ("1", True), ("YES", True), ("on", True),
                          ("false", False), ("0", False), ("nope", False)]:
        monkeypatch.setenv("X_FLAG", raw)
        assert _bool("X_FLAG", not expected) is expected


@pytest.mark.parametrize(
    "raw,expected_prefix",
    [
        ("postgres://u:p@host/db", "postgresql+asyncpg://"),
        ("postgresql://u:p@host/db", "postgresql+asyncpg://"),
        ("sqlite:///tmp/x.db", "sqlite+aiosqlite:///"),
        ("sqlite+aiosqlite:///tmp/x.db", "sqlite+aiosqlite:///"),
    ],
)
def test_from_env_database_url_normalization(
    monkeypatch: pytest.MonkeyPatch, raw: str, expected_prefix: str
) -> None:
    monkeypatch.setenv("DATABASE_URL", raw)
    assert Settings.from_env().database_url.startswith(expected_prefix)


def test_from_env_reads_all_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    env = {
        "ADMIN_TOKEN": "adm",
        "DEMO_API_KEY": "sk-demo-x",
        "DATABASE_URL": "sqlite+aiosqlite:///tmp/x.db",
        "REDIS_URL": "redis://localhost:6379/0",
        "QDRANT_URL": "http://localhost:6333",
        "QDRANT_COLLECTION": "coll",
        "CACHE_TTL_SECONDS": "60",
        "CACHE_THRESHOLD": "0.5",
        "MOCK_LATENCY_MS": "7",
        "ALLOW_MOCK_FALLBACK": "false",
        "OPENAI_API_KEY": "o",
        "GEMINI_API_KEY": "g",
        "GROQ_API_KEY": "q",
        "GENERIC_PROVIDER_BASE_URL": "http://localhost:9999/v1",
        "GENERIC_PROVIDER_API_KEY": "gen",
        "OTEL_CONSOLE_EXPORTER": "true",
    }
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    s = Settings.from_env()
    assert (s.admin_token, s.demo_api_key) == ("adm", "sk-demo-x")
    assert s.redis_url and s.qdrant_url and s.qdrant_collection == "coll"
    assert (s.cache_ttl_seconds, s.cache_threshold, s.mock_latency_ms) == (60, 0.5, 7)
    assert s.allow_mock_fallback is False
    assert (s.openai_api_key, s.gemini_api_key, s.groq_api_key) == ("o", "g", "q")
    assert s.generic_base_url == "http://localhost:9999/v1"
    assert s.generic_api_key == "gen"
    assert s.otel_console is True


def test_settings_defaults() -> None:
    s = Settings()
    assert s.cache_threshold == 0.94
    assert s.embedding_dim == 384
    assert s.allow_mock_fallback is True


async def test_state_memory_backends_and_seed_idempotent(tmp_path) -> None:  # type: ignore[no-untyped-def]
    settings = Settings(
        database_url=f"sqlite+aiosqlite:///{tmp_path}/s.db",
        demo_api_key="sk-seed-test",
        mock_latency_ms=1,
    )
    state = GatewayState(settings)
    assert state.cache.l1_name == "memory"
    assert state.cache.l2_name == "memory"
    assert set(state.providers) == {"mock", "openai", "gemini", "groq", "generic"}
    assert set(state.circuits) == set(state.providers)
    await state.init_db_and_seed()
    await state.init_db_and_seed()  # second call: key exists, no duplicate
    from sqlalchemy import func, select

    from app.models import ApiKey

    async with state.session_factory() as session:
        count = (await session.execute(select(func.count()).select_from(ApiKey))).scalar_one()
    assert count == 1
    await state.close()


async def test_state_redis_and_qdrant_backends_construct(  # type: ignore[no-untyped-def]
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Construction must select redis/qdrant backends without connecting."""
    import qdrant_client

    class FakeAsyncQdrantClient:
        def __init__(self, url: str) -> None:
            self.url = url

    # Avoid the real client's server-version probe (network) in unit tests.
    monkeypatch.setattr(qdrant_client, "AsyncQdrantClient", FakeAsyncQdrantClient)
    settings = Settings(
        database_url=f"sqlite+aiosqlite:///{tmp_path}/s2.db",
        redis_url="redis://localhost:6399/0",
        qdrant_url="http://localhost:6399",
        mock_latency_ms=1,
    )
    state = GatewayState(settings)
    assert state.cache.l1_name == "redis"
    assert state.cache.l2_name == "qdrant"
    await state.close()


def test_metrics_render() -> None:
    metrics.REQUESTS.labels(model="mock-llm", cache_status="MISS", provider="mock").inc()
    body, content_type = metrics.render()
    text = body.decode()
    for name in (
        "gateway_requests_total",
        "cache_hits_total",
        "cache_latency_seconds",
        "provider_failovers_total",
        "cost_saved_usd_total",
        "circuit_breaker_state",
    ):
        assert name in text
    assert "text/plain" in content_type


def test_telemetry_setup_both_modes() -> None:
    assert setup_telemetry(False) is not None
    assert setup_telemetry(True) is not None


def test_utcnow_is_timezone_aware() -> None:
    assert utcnow().tzinfo is not None

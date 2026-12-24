# ruff: noqa: S101  (asserts are the test mechanism)
from types import SimpleNamespace

import pytest

from app.circuit import CircuitBreaker
from app.config import Settings
from app.providers import ProviderError
from app.routes import call_providers, write_audit
from app.schemas import ChatRequest


async def test_write_audit_failure_is_swallowed(gateway) -> None:  # type: ignore[no-untyped-def]
    # Unknown column -> UsageLog(**row) raises; audit must never break requests.
    await write_audit(gateway.state, {"not_a_column": 1})


class ExplodingProvider:
    name = "openai"
    chaos_enabled = False

    async def complete(self, *args: object) -> object:
        raise RuntimeError("kaboom")


class OkProvider:
    name = "mock"
    chaos_enabled = False

    async def complete(self, model, messages, temperature, max_tokens):  # type: ignore[no-untyped-def]
        from app.providers import ProviderResult

        return ProviderResult("ok", 1, 1)


def _fake_state(providers: dict, circuits: dict) -> SimpleNamespace:  # type: ignore[type-arg]
    return SimpleNamespace(
        settings=Settings(allow_mock_fallback=True),
        providers=providers,
        circuits=circuits,
    )


async def test_call_providers_generic_exception_fails_over() -> None:
    state = _fake_state(
        {"openai": ExplodingProvider(), "mock": OkProvider()},
        {"openai": CircuitBreaker("openai"), "mock": CircuitBreaker("mock")},
    )
    body = ChatRequest(
        model="gpt-4o-mini", messages=[{"role": "user", "content": "hi"}]  # type: ignore[list-item]
    )
    result, used = await call_providers(state, body)  # type: ignore[arg-type]
    assert used == "mock"
    assert result.content == "ok"
    assert state.circuits["openai"].failures == 1


async def test_call_providers_all_circuits_open() -> None:
    openai_cb = CircuitBreaker("openai")
    mock_cb = CircuitBreaker("mock")
    for cb in (openai_cb, mock_cb):
        for _ in range(3):
            cb.record_failure()
    state = _fake_state(
        {"openai": ExplodingProvider(), "mock": OkProvider()},
        {"openai": openai_cb, "mock": mock_cb},
    )
    body = ChatRequest(
        model="gpt-4o-mini", messages=[{"role": "user", "content": "hi"}]  # type: ignore[list-item]
    )
    with pytest.raises(ProviderError) as exc:
        await call_providers(state, body)  # type: ignore[arg-type]
    assert exc.value.status == 503


async def test_health_ready_degraded_when_backends_fail(gateway) -> None:  # type: ignore[no-untyped-def]
    state = gateway.state

    async def boom() -> bool:
        raise RuntimeError("down")

    async def false_health() -> bool:
        return False

    state.cache.l1.health = false_health  # type: ignore[method-assign]
    state.cache.vector.health = boom  # type: ignore[method-assign]
    resp = await gateway.client.get("/health/ready")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "degraded"
    assert body["checks"]["cache"] == "error"
    assert body["checks"]["vector"] == "error"
    assert body["checks"]["db"] == "ok"


async def test_health_ready_degraded_when_db_fails(gateway, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    def broken_factory() -> object:
        raise RuntimeError("db down")

    monkeypatch.setattr(gateway.state, "session_factory", broken_factory)
    resp = await gateway.client.get("/health/ready")
    body = resp.json()
    assert body["status"] == "degraded"
    assert body["checks"]["db"] == "error"

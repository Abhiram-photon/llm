# ruff: noqa: S101  (asserts are the test mechanism)
import pytest

import app.circuit as circuit_mod
from app.circuit import CircuitBreaker


class FakeClock:
    def __init__(self, now: float = 1000.0) -> None:
        self.now = now

    def monotonic(self) -> float:
        return self.now


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> FakeClock:
    fake = FakeClock()
    monkeypatch.setattr(circuit_mod, "time", fake)
    return fake


def test_starts_closed_and_allows(clock: FakeClock) -> None:
    cb = CircuitBreaker("mock")
    assert cb.state == "closed"
    assert cb.allow() is True
    assert cb.gauge_value == 0


def test_opens_after_three_consecutive_failures(clock: FakeClock) -> None:
    cb = CircuitBreaker("openai")
    cb.record_failure()
    cb.record_failure()
    assert cb.state == "closed"
    assert cb.allow() is True
    cb.record_failure()
    assert cb.state == "open"
    assert cb.failures == 3
    assert cb.allow() is False
    assert cb.gauge_value == 1


def test_success_resets_failure_streak(clock: FakeClock) -> None:
    cb = CircuitBreaker("openai")
    cb.record_failure()
    cb.record_failure()
    cb.record_success()
    assert cb.failures == 0
    assert cb.successes == 1
    assert cb.state == "closed"
    cb.record_failure()
    cb.record_failure()
    assert cb.state == "closed"  # streak restarted


def test_half_open_after_timeout_then_success_closes(clock: FakeClock) -> None:
    cb = CircuitBreaker("groq", half_open_after=10.0)
    for _ in range(3):
        cb.record_failure()
    assert cb.allow() is False
    clock.now += 9.9
    assert cb.allow() is False
    clock.now += 0.1  # exactly at the timeout
    assert cb.allow() is True
    assert cb.state == "half_open"
    assert cb.gauge_value == 2
    cb.record_success()
    assert cb.state == "closed"
    assert cb.failures == 0


def test_half_open_failure_reopens_immediately(clock: FakeClock) -> None:
    cb = CircuitBreaker("gemini", half_open_after=10.0)
    for _ in range(3):
        cb.record_failure()
    clock.now += 10.0
    assert cb.allow() is True
    assert cb.state == "half_open"
    cb.record_failure()  # single failure in half-open reopens
    assert cb.state == "open"
    assert cb.allow() is False
    clock.now += 10.0
    assert cb.allow() is True


def test_reset(clock: FakeClock) -> None:
    cb = CircuitBreaker("mock")
    for _ in range(3):
        cb.record_failure()
    cb.record_success()
    cb.record_failure()
    cb.reset()
    assert (cb.state, cb.failures, cb.successes, cb.opened_at) == ("closed", 0, 0, 0.0)
    assert cb.allow() is True


def test_custom_threshold(clock: FakeClock) -> None:
    cb = CircuitBreaker("generic", failure_threshold=1)
    cb.record_failure()
    assert cb.state == "open"

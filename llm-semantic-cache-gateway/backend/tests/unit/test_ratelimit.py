# ruff: noqa: S101  (asserts are the test mechanism)
import pytest

import app.ratelimit as ratelimit_mod
from app.ratelimit import MemoryRateLimiter, RedisRateLimiter


class FakeClock:
    def __init__(self, now: float = 5000.0) -> None:
        self.now = now

    def monotonic(self) -> float:
        return self.now

    def time(self) -> float:
        return self.now


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> FakeClock:
    fake = FakeClock()
    monkeypatch.setattr(ratelimit_mod, "time", fake)
    return fake


async def test_allows_up_to_limit_then_blocks(clock: FakeClock) -> None:
    limiter = MemoryRateLimiter(window_seconds=60.0)
    assert await limiter.check("key-1", 2) == (True, 0)
    assert await limiter.check("key-1", 2) == (True, 0)
    allowed, retry = await limiter.check("key-1", 2)
    assert allowed is False
    assert 1 <= retry <= 61


async def test_limit_is_per_key(clock: FakeClock) -> None:
    limiter = MemoryRateLimiter()
    assert (await limiter.check("a", 1))[0] is True
    assert (await limiter.check("a", 1))[0] is False
    assert (await limiter.check("b", 1))[0] is True  # other key unaffected


async def test_window_expiry_frees_slots(clock: FakeClock) -> None:
    limiter = MemoryRateLimiter(window_seconds=60.0)
    await limiter.check("k", 1)
    assert (await limiter.check("k", 1))[0] is False
    clock.now += 59.0
    assert (await limiter.check("k", 1))[0] is False  # still inside window
    clock.now += 2.0  # now past the 60s window
    assert (await limiter.check("k", 1))[0] is True


async def test_sliding_window_partial_expiry(clock: FakeClock) -> None:
    limiter = MemoryRateLimiter(window_seconds=60.0)
    await limiter.check("k", 2)  # t=5000
    clock.now += 30.0
    await limiter.check("k", 2)  # t=5030
    assert (await limiter.check("k", 2))[0] is False
    clock.now += 31.0  # t=5061: first hit expired, second still counts
    assert (await limiter.check("k", 2))[0] is True
    assert (await limiter.check("k", 2))[0] is False


async def test_retry_after_counts_down(clock: FakeClock) -> None:
    limiter = MemoryRateLimiter(window_seconds=60.0)
    await limiter.check("k", 1)
    _, retry_now = await limiter.check("k", 1)
    clock.now += 30.0
    _, retry_later = await limiter.check("k", 1)
    assert retry_later < retry_now


class FakeRedisScript:
    def __init__(self, results: list[list[int]]) -> None:
        self.results = results
        self.calls: list[dict] = []

    async def __call__(self, keys: list[str], args: list) -> list[int]:  # type: ignore[type-arg]
        self.calls.append({"keys": keys, "args": args})
        return self.results.pop(0)


class FakeRedis:
    def __init__(self, script: FakeRedisScript) -> None:
        self._script = script
        self.registered: str | None = None

    def register_script(self, lua: str) -> FakeRedisScript:
        self.registered = lua
        return self._script


async def test_redis_limiter_delegates_to_lua_script(clock: FakeClock) -> None:
    script = FakeRedisScript([[1, 0], [0, 42]])
    redis = FakeRedis(script)
    limiter = RedisRateLimiter(redis, window_seconds=60.0)
    assert redis.registered is not None and "ZREMRANGEBYSCORE" in redis.registered
    assert await limiter.check("key-9", 10) == (True, 0)
    assert await limiter.check("key-9", 10) == (False, 42)
    assert script.calls[0]["keys"] == ["ratelimit:key-9"]
    # args: now, window, limit, unique member
    assert script.calls[0]["args"][1:3] == [60.0, 10]
    assert script.calls[0]["args"][3] != script.calls[1]["args"][3]

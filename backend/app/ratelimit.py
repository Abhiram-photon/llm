"""Per-virtual-key rate limiting: RPM + TPM + daily USD budget.

Two-phase reservation model, identical in both backends:

* ``pre_check`` atomically checks all three limits and, if allowed,
  reserves the estimated tokens/cost (RPM slot + TPM estimate + USD
  estimate).  Because the estimate is reserved up front, concurrent
  requests cannot race past a limit while providers are in flight.
* ``charge`` reconciles the reservation with actual tokens/cost after
  the response is known (cache hit: actual cost 0; provider failure:
  charge 0/0 releases the token/cost reservation; the RPM slot stays
  consumed, matching the historical RPM-only behaviour).

Redis path: ``pre_check`` is ONE Lua script (prune, count, compare,
reserve) executed via ``register_script``; ``charge`` is a second
atomic Lua script.  Embedded path: the same logic under one
``asyncio.Lock``.  ``check`` is the legacy RPM-only sliding window,
kept byte-compatible for existing callers/tests; it shares the RPM
window with ``pre_check``.

Daily USD counters are keyed by UTC date and expire after two days in
Redis.  In embedded mode they live in process memory, so a restart
resets the day's spend (documented lean-stack trade-off; use Redis
for durable/multi-instance enforcement).
"""

import asyncio
import time
import uuid
from collections import defaultdict, deque
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

# Atomic sliding-window limiter: prune, count, add -- all in one Lua script so
# concurrent requests cannot race past the limit. Returns {allowed, retry_after_s}.
SLIDING_WINDOW_LUA = """
local key = KEYS[1]
local now = tonumber(ARGV[1])
local window = tonumber(ARGV[2])
local limit = tonumber(ARGV[3])
local member = ARGV[4]
redis.call('ZREMRANGEBYSCORE', key, '-inf', now - window)
local count = redis.call('ZCARD', key)
if count >= limit then
  local oldest = redis.call('ZRANGE', key, 0, 0, 'WITHSCORES')
  local retry = window
  if oldest[2] then retry = math.max(1, math.ceil(oldest[2] + window - now)) end
  return {0, retry}
end
redis.call('ZADD', key, now, member)
redis.call('EXPIRE', key, math.ceil(window))
return {1, 0}
"""

# Unified pre-check + reservation in ONE script.
# KEYS: rpm zset, tpm zset, tpm amounts hash, daily-usd string, reservations hash
# ARGV: now, window, rpm_limit, tpm_limit, daily_usd_budget,
#       est_tokens, est_cost_usd, member, usd_retry_after_s
# Returns {allowed, retry_after_s, limit_name}
PRE_CHECK_LUA = """
local rpm_key, tpm_key, amounts_key, usd_key, res_key =
  KEYS[1], KEYS[2], KEYS[3], KEYS[4], KEYS[5]
local now = tonumber(ARGV[1])
local window = tonumber(ARGV[2])
local rpm_limit = tonumber(ARGV[3])
local tpm_limit = tonumber(ARGV[4])
local usd_budget = tonumber(ARGV[5])
local est_tokens = tonumber(ARGV[6])
local est_cost = tonumber(ARGV[7])
local member = ARGV[8]
local usd_retry = tonumber(ARGV[9])
redis.call('ZREMRANGEBYSCORE', rpm_key, '-inf', now - window)
local expired = redis.call('ZRANGEBYSCORE', tpm_key, '-inf', now - window)
for _, m in ipairs(expired) do redis.call('HDEL', amounts_key, m) end
redis.call('ZREMRANGEBYSCORE', tpm_key, '-inf', now - window)
if redis.call('ZCARD', rpm_key) >= rpm_limit then
  local oldest = redis.call('ZRANGE', rpm_key, 0, 0, 'WITHSCORES')
  local retry = window
  if oldest[2] then retry = math.max(1, math.ceil(oldest[2] + window - now)) end
  return {0, retry, 'rpm'}
end
local tpm_used = 0
for _, v in ipairs(redis.call('HVALS', amounts_key)) do
  tpm_used = tpm_used + tonumber(v)
end
if tpm_used + est_tokens > tpm_limit then
  local oldest = redis.call('ZRANGE', tpm_key, 0, 0, 'WITHSCORES')
  local retry = window
  if oldest[2] then retry = math.max(1, math.ceil(oldest[2] + window - now)) end
  return {0, retry, 'tpm'}
end
local usd_used = tonumber(redis.call('GET', usd_key) or '0')
if usd_used + est_cost > usd_budget + 0.000000000001 then
  return {0, usd_retry, 'daily_usd_budget'}
end
redis.call('ZADD', rpm_key, now, member)
redis.call('EXPIRE', rpm_key, math.ceil(window))
redis.call('ZADD', tpm_key, now, member)
redis.call('EXPIRE', tpm_key, math.ceil(window))
redis.call('HSET', amounts_key, member, est_tokens)
redis.call('EXPIRE', amounts_key, math.ceil(window))
redis.call('INCRBYFLOAT', usd_key, est_cost)
redis.call('EXPIRE', usd_key, 172800)
redis.call('HSET', res_key, member, est_tokens .. '|' .. est_cost)
redis.call('EXPIRE', res_key, 172800)
return {1, 0, ''}
"""

# Reconcile a reservation with actuals, atomically.
# KEYS: tpm zset, tpm amounts hash, daily-usd string, reservations hash
# ARGV: member, actual_tokens, actual_cost_usd. Returns 1 if reconciled.
CHARGE_LUA = """
local tpm_key, amounts_key, usd_key, res_key = KEYS[1], KEYS[2], KEYS[3], KEYS[4]
local member = ARGV[1]
local actual_tokens = tonumber(ARGV[2])
local actual_cost = tonumber(ARGV[3])
local reservation = redis.call('HGET', res_key, member)
if not reservation then return 0 end
local sep = string.find(reservation, '|', 1, true)
local est_cost = tonumber(string.sub(reservation, sep + 1))
if redis.call('ZSCORE', tpm_key, member) then
  redis.call('HSET', amounts_key, member, actual_tokens)
end
redis.call('INCRBYFLOAT', usd_key, actual_cost - est_cost)
redis.call('EXPIRE', usd_key, 172800)
redis.call('HDEL', res_key, member)
return 1
"""


@dataclass(frozen=True)
class RateLimitDecision:
    allowed: bool
    retry_after: int = 0
    limit: str | None = None  # "rpm" | "tpm" | "daily_usd_budget"
    reservation_id: str | None = None
    day: str = ""  # UTC date the USD reservation was booked against


def _utc_day_and_retry(now_wall: float) -> tuple[str, int]:
    moment = datetime.fromtimestamp(now_wall, tz=UTC)
    midnight = (moment + timedelta(days=1)).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    return moment.date().isoformat(), max(1, int((midnight - moment).total_seconds()))


class RateLimiter(Protocol):
    async def check(self, key_id: str, rpm_limit: int) -> tuple[bool, int]: ...

    async def pre_check(
        self, key_id: str, rpm_limit: int, tpm_limit: int,
        daily_usd_budget: float, estimated_tokens: int,
        estimated_cost_usd: float,
    ) -> RateLimitDecision: ...

    async def charge(
        self, key_id: str, reservation_id: str, day: str,
        actual_tokens: int, actual_cost_usd: float,
    ) -> None: ...


class MemoryRateLimiter:
    """In-process equivalent of the Lua scripts (one lock makes it atomic)."""

    def __init__(self, window_seconds: float = 60.0) -> None:
        self._window = window_seconds
        self._hits: dict[str, deque[float]] = defaultdict(deque)
        self._tpm: dict[str, deque[tuple[float, str]]] = defaultdict(deque)
        self._amounts: dict[str, int] = {}  # reservation_id -> tokens
        self._usd: dict[tuple[str, str], float] = defaultdict(float)
        self._reservations: dict[str, tuple[str, float, str]] = {}
        self._lock = asyncio.Lock()

    def _prune(self, key_id: str, now: float) -> None:
        q = self._hits[key_id]
        while q and q[0] <= now - self._window:
            q.popleft()
        tpm_q = self._tpm[key_id]
        while tpm_q and tpm_q[0][0] <= now - self._window:
            _, member = tpm_q.popleft()
            self._amounts.pop(member, None)

    async def check(self, key_id: str, rpm_limit: int) -> tuple[bool, int]:
        async with self._lock:
            now = time.monotonic()
            self._prune(key_id, now)
            q = self._hits[key_id]
            if len(q) >= rpm_limit:
                retry = max(1, int(q[0] + self._window - now) + 1) if q else 60
                return False, retry
            q.append(now)
            return True, 0

    async def pre_check(
        self, key_id: str, rpm_limit: int, tpm_limit: int,
        daily_usd_budget: float, estimated_tokens: int,
        estimated_cost_usd: float,
    ) -> RateLimitDecision:
        async with self._lock:
            now = time.monotonic()
            day, usd_retry = _utc_day_and_retry(time.time())
            self._prune(key_id, now)
            hits = self._hits[key_id]
            if len(hits) >= rpm_limit:
                retry = max(1, int(hits[0] + self._window - now) + 1) if hits else 60
                return RateLimitDecision(False, retry, "rpm", day=day)
            tpm_q = self._tpm[key_id]
            tpm_used = sum(self._amounts.get(member, 0) for _, member in tpm_q)
            if tpm_used + estimated_tokens > tpm_limit:
                retry = (
                    max(1, int(tpm_q[0][0] + self._window - now) + 1)
                    if tpm_q else int(self._window)
                )
                return RateLimitDecision(False, retry, "tpm", day=day)
            if self._usd[(key_id, day)] + estimated_cost_usd > daily_usd_budget + 1e-12:
                return RateLimitDecision(
                    False, usd_retry, "daily_usd_budget", day=day
                )
            member = uuid.uuid4().hex
            hits.append(now)
            tpm_q.append((now, member))
            self._amounts[member] = estimated_tokens
            self._usd[(key_id, day)] += estimated_cost_usd
            self._reservations[member] = (key_id, estimated_cost_usd, day)
            return RateLimitDecision(True, 0, None, member, day)

    async def charge(
        self, key_id: str, reservation_id: str, day: str,
        actual_tokens: int, actual_cost_usd: float,
    ) -> None:
        async with self._lock:
            reservation = self._reservations.pop(reservation_id, None)
            if reservation is None:
                return
            _, estimated_cost, booked_day = reservation
            if reservation_id in self._amounts:
                self._amounts[reservation_id] = actual_tokens
            self._usd[(key_id, booked_day or day)] += (
                actual_cost_usd - estimated_cost
            )


class RedisRateLimiter:
    def __init__(self, client: Any, window_seconds: float = 60.0) -> None:
        self._r = client
        self._window = window_seconds
        self._pre_check_script = client.register_script(PRE_CHECK_LUA)
        self._charge_script = client.register_script(CHARGE_LUA)
        self._script = client.register_script(SLIDING_WINDOW_LUA)

    async def check(self, key_id: str, rpm_limit: int) -> tuple[bool, int]:
        result = await self._script(
            keys=[f"ratelimit:{key_id}"],
            args=[time.time(), self._window, rpm_limit, uuid.uuid4().hex],
        )
        allowed, retry = int(result[0]), int(result[1])
        return allowed == 1, retry

    async def pre_check(
        self, key_id: str, rpm_limit: int, tpm_limit: int,
        daily_usd_budget: float, estimated_tokens: int,
        estimated_cost_usd: float,
    ) -> RateLimitDecision:
        now = time.time()
        day, usd_retry = _utc_day_and_retry(now)
        member = uuid.uuid4().hex
        result = await self._pre_check_script(
            keys=[
                f"ratelimit:{key_id}",
                f"ratelimit:tpm:{key_id}",
                f"ratelimit:tpm_amounts:{key_id}",
                f"ratelimit:usd:{key_id}:{day}",
                f"ratelimit:reservations:{key_id}",
            ],
            args=[
                now, self._window, rpm_limit, tpm_limit, daily_usd_budget,
                estimated_tokens, estimated_cost_usd, member, usd_retry,
            ],
        )
        allowed = int(result[0]) == 1
        limit = str(result[2]) or None
        return RateLimitDecision(
            allowed=allowed,
            retry_after=int(result[1]),
            limit=None if allowed else limit,
            reservation_id=member if allowed else None,
            day=day,
        )

    async def charge(
        self, key_id: str, reservation_id: str, day: str,
        actual_tokens: int, actual_cost_usd: float,
    ) -> None:
        await self._charge_script(
            keys=[
                f"ratelimit:tpm:{key_id}",
                f"ratelimit:tpm_amounts:{key_id}",
                f"ratelimit:usd:{key_id}:{day}",
                f"ratelimit:reservations:{key_id}",
            ],
            args=[reservation_id, actual_tokens, actual_cost_usd],
        )

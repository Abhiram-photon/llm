# ADR 0002: Circuit breaker and provider failover

## Status

Accepted (Phase 1).

## Context

The gateway fronts multiple LLM providers (mock, OpenAI, Gemini, Groq, generic
HTTP). Providers fail in ways that are expensive if handled naively: a provider
that hangs until timeout on every request adds its full timeout to every miss
and holds gateway concurrency (connections, tasks, memory) hostage. At the
PRD's reference load, misses already dominate in-flight requests; a dead
provider without a breaker multiplies that.

Routing is by model prefix (`gpt-*` to OpenAI, `gemini-*` to Gemini,
`llama-*` to Groq, `mock-llm` to mock). A model is not always served by an
equivalent model elsewhere, so failover is a degradation decision, not a
transparent substitution: the caller must be able to see which provider
actually answered (`X-Provider-Used`).

Local development and tests also need a deterministic way to force provider
failure, otherwise failover and breaker behavior cannot be exercised on
demand. The admin chaos toggle exists for this.

## Decision

- **Failover chain**: providers are tried in order determined by model prefix,
  skipping providers with no configured API key and providers whose circuit
  breaker is open. The mock provider is appended last **only** when
  `ALLOW_MOCK_FALLBACK=true` (default true locally; must be false wherever
  real traffic is served, because a mock answer is not a real model answer).
- **Circuit breaker per provider**:
  - Closed: requests flow; consecutive failures are counted.
  - Opens after **3 consecutive failures**. While open, requests skip the
    provider immediately, without waiting for a timeout.
  - After **10 seconds** open, the breaker half-opens and admits a trial
    request. Success closes the breaker and resets the failure counter;
    failure re-opens it for another 10 seconds.
  - A success in closed state resets the consecutive-failure counter.
- **Failure definition**: connection error, timeout, or provider 5xx.
  Provider 4xx caused by the request itself (for example an invalid model
  name) is not a provider-health signal and does not count toward the
  breaker; it is returned or fails over per routing rules without tripping
  the breaker.
- **Timeouts** on provider calls are bounded (connect and read) so a single
  attempt cannot consume the whole miss latency budget.
- **Exhaustion**: if every provider in the chain fails or is circuit-open,
  the gateway returns HTTP 502 with `X-Request-ID`. It never fabricates a
  completion. Cache hits are unaffected because they need no provider.
- **Admin controls**: `POST /admin/providers/{name}/chaos {enabled}` forces a
  provider's calls to fail; `POST /admin/providers/{name}/reset` closes its
  breaker and zeroes counters; `GET /admin/providers` exposes state
  (`closed` / `open` / `half_open`), failures, successes, and chaos flag.
  Breaker and chaos state are shared across replicas via Redis when present,
  and are per-process on the embedded fallback.
- **Observability**: `provider_failovers_total` and `circuit_breaker_state`
  metrics; every response carries `X-Provider-Used`; audit records store the
  provider that answered.

## Consequences

Positive:

- A dead or hanging provider stops consuming timeout budget after 3 failures;
  subsequent requests fail over immediately, protecting miss latency and
  gateway concurrency.
- Failover keeps the gateway answering during a single-provider outage,
  supporting the 99.9% availability target. Cache hits further cushion
  provider outages for repeated prompts.
- Chaos toggles make the whole mechanism testable end-to-end (see
  `backend/tests/integration/test_resilience_streaming.py`) and demonstrable
  without waiting
  for a real outage.
- `X-Provider-Used` keeps degradation visible to callers instead of silent.

Negative / costs:

- Failover can change answer quality or style when a different provider/model
  answers. Callers who require a specific provider must detect this via
  `X-Provider-Used`; the gateway does not pin requests to one provider.
- Breaker thresholds are a trade-off: 3 failures / 10 s is responsive but can
  flap under intermittent errors, sending trial requests into a still-sick
  provider every 10 s. That cost is bounded (one trial per half-open window)
  and accepted for Phase 1.
- If mock fallback is left enabled outside local development, real requests
  can receive deterministic mock answers during an outage, and those answers
  can be cached. This is a named configuration hazard (design doc failure
  matrix); mitigation is operational: set `ALLOW_MOCK_FALLBACK=false` and
  purge cache after any incident where mock answers were served.
- Per-process breaker state on the embedded fallback means replicas would
  trip independently; multi-replica deployment requires the Redis-backed
  state.

Alternatives considered:

- **Retry same provider with backoff**: helps transient blips but worsens
  latency against a hard-down provider and does nothing for a hanging one.
  Failover plus breaker subsumes the useful part.
- **No breaker, timeout only**: every miss pays the dead provider's timeout
  indefinitely. Rejected on latency and concurrency grounds.
- **Health-check-based routing only**: background probes lag real failure and
  do not reflect per-request error modes (auth, quota, model-specific 5xx).
  Breaker state from real traffic is the primary signal; probes may be added
  later as a supplement.

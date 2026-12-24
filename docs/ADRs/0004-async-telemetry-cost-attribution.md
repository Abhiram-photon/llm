# ADR 0004: Asynchronous telemetry and cost attribution

## Status

Accepted (Phase 1).

## Context

Every request must be accounted for: which tenant and key, which model, cache
status (HIT-L1 / HIT-L2 / MISS / BYPASS), provider used, latency, token
usage, modeled cost, and cost saved by a hit. This data drives the admin
analytics endpoint, the audit listing, Prometheus metrics, per-key daily
token budgets, and any future billing or chargeback.

Writing this record synchronously on the request path has two costs:

1. Latency: an L1 hit targets p95 < 15 ms. A database insert on that path
   spends a large fraction of the budget on bookkeeping, and a slow database
   makes fast hits slow.
2. Availability coupling: if Postgres is down, synchronous audit either fails
   requests that could have been served from cache, or forces an
   error-handling decision on every request path.

Cost attribution also needs a consistent model. Provider prices change and
differ by model and by prompt vs completion tokens. The gateway uses a
per-1k-token price table in code; `cost_saved_usd` on a hit equals the full
modeled cost of the completion, and `cost_spent_usd` accrues on misses and
bypasses. These are estimates for visibility, not invoices (PRD non-goals).

## Decision

- **Telemetry is asynchronous.** After the response is determined, the
  gateway enqueues an audit/cost event (request id, tenant, key id, model,
  cache status, provider, latency, prompt/completion tokens, cost,
  cost saved, timestamp) onto an in-process queue. A background writer
  batches events into Postgres (or SQLite on the embedded fallback).
  Prometheus counters are updated in-process at request time, since they are
  cheap and are the real-time signal; durable audit rows follow via the
  queue.
- **Bounded queue with explicit drop behavior.** If the queue is full (for
  example during a database outage), events are dropped and a drop counter
  metric is incremented, rather than blocking requests or growing memory
  without bound. Drops are therefore visible, not silent.
- **Cost model**: a static per-1k-token price table in code, split by model
  and by prompt/completion tokens. Each event records the computed
  `cost_usd` and `cost_saved_usd` at request time, so historical aggregates
  do not change when the price table is later edited. `X-Cost-Saved-USD` on
  the response carries the same figure for that request.
- **Token budget settlement** uses actual usage from the provider response.
  The pre-request budget check uses the key's recorded usage; settlement
  increments usage after a provider-served completion. Cache hits do not
  consume provider tokens and do not accrue against the token budget (they
  do count toward RPM). A small overshoot is possible when concurrent
  requests pass the pre-check before settlement lands; the budget is a
  guardrail, not a hard financial cap, and this is documented rather than
  hidden.
- **No content in telemetry.** Audit events contain no prompt or completion
  text. The audit log must not become a second copy of tenant data.
- **Analytics read from aggregates.** `GET /admin/analytics` computes totals,
  hit ratio, cost saved/spent, and latency percentiles from audit data (and
  in-process counters where appropriate); `GET /admin/audit` lists recent
  per-request records keyed by `X-Request-ID`.

## Consequences

Positive:

- Cache hits stay fast: no database write on the hit path, protecting the
  L1/L2 latency targets.
- A database outage degrades accounting, not serving. Cached and provider
  responses continue (auth for unverifiable keys still fails closed; see
  design doc failure matrix), and queued events flush on recovery.
- Cost figures are consistent per request (header, audit row, analytics
  aggregate all derive from the same event and price table) and stable
  historically because the computed values are stored, not recomputed.
- Batching audit inserts reduces database write load versus one insert per
  request at high QPS.

Negative / costs:

- **Loss window**: events still in the queue when the process crashes are
  lost. Audit completeness is therefore an SLO (>= 99.9% of requests), not
  an absolute guarantee. Deployments needing exact accounting for billing
  would need a durable queue (for example writing events to Redis/Kafka
  before responding), which Phase 1 explicitly does not claim.
- Analytics are eventually consistent: a request may be visible in metrics
  before its audit row lands. The admin UI must tolerate small lags.
- Token budget enforcement is approximate under concurrency, as described
  above. RPM limiting, by contrast, is exact (atomic sliding window, design
  doc section 6.2), because abuse control needs exactness more than budget
  accounting does.
- Static price table drifts from real provider pricing unless maintained.
  Cost saved/spent are labeled estimates everywhere they surface.

Alternatives considered:

- **Synchronous audit insert**: simplest consistency story, rejected on hit
  latency and availability coupling.
- **Durable event log before response (outbox/Kafka)**: stronger guarantees,
  but adds infrastructure that contradicts the zero-dependency embedded mode
  and is disproportionate for Phase 1 estimates-grade accounting. Revisit if
  billing-grade records become a requirement.
- **Metrics-only, no per-request audit**: loses per-request traceability by
  `X-Request-ID` and per-tenant attribution detail that the admin API
  contract requires.

# Product Requirements Document: LLM Semantic Cache Gateway

Status: Phase 1 specification. This document defines intended behavior and
targets. It does not claim that any target has been measured in production.

## 1. Problem

Applications that call large language models repeatedly pay full provider
latency and token cost for identical or near-identical prompts. Examples
include support questions phrased slightly differently, repeated classification
requests, and retries of the same completion. A gateway in front of providers
can answer some of those requests from cache, but only if it does so without
leaking one tenant's cached answers to another tenant, without caching
sensitive or adversarial prompts, and without turning a provider outage into a
gateway outage.

## 2. Product summary

The gateway exposes an OpenAI-compatible chat completions API on port 8000.
For each authenticated request it:

1. Authenticates the API key and resolves the tenant.
2. Applies per-key rate limits (requests per minute and a daily token budget).
3. Looks up an exact-match entry (L1) and then a semantic-match entry (L2)
   inside a namespace scoped by tenant, model, temperature bucket, and system
   prompt hash.
4. On a miss, calls the provider selected by model prefix, with failover and a
   per-provider circuit breaker.
5. Writes the response to cache only if write-side guardrails pass (no detected
   PII, no prompt-injection signature).
6. Returns the completion with headers describing cache status, provider,
   latency, and estimated cost saved, and records an audit/telemetry event.

An admin API supports key management, provider chaos toggles and resets, cache
inspection and purge, audit listing, and aggregate analytics. A web frontend on
port 3000 provides overview, playground, key management, and cache explorer
pages. Prometheus metrics are exposed at `GET /metrics`.

## 3. Users

| User | Need |
| --- | --- |
| Application developer | Drop-in OpenAI-compatible endpoint; predictable cache headers; opt-out per request. |
| Platform operator | Key provisioning, revocation, rate limits, cache purge, provider health, cost visibility. |
| Tenant administrator | Assurance that cached content is isolated per tenant and can be purged. |
| Evaluator / demo user | Local run with a deterministic mock provider, no external API keys required. |

## 4. Functional requirements

### 4.1 Chat completions

- `POST /v1/chat/completions` accepts `{model, messages, temperature?, stream?,
  max_tokens?}` where each message is `{role, content}`.
- Authentication is `Authorization: Bearer <api_key>`. A missing, unknown, or
  revoked key returns HTTP 401 and the request is not served from cache or by a
  provider.
- Non-streaming responses use the OpenAI shape: `{id, object:
  "chat.completion", created, model, choices:[{index, message:{role, content},
  finish_reason}], usage:{prompt_tokens, completion_tokens, total_tokens}}`.
- Streaming responses (`stream: true`) use server-sent events: one
  `data: {...chat.completion.chunk...}` line per chunk with
  `choices[].delta.content`, terminated by `data: [DONE]`. A cached response
  may be replayed as chunks; the client-visible contract is identical.
- `GET /v1/models` returns `{object:"list", data:[{id, object:"model",
  owned_by}]}` listing `mock-llm`, `gpt-4o-mini`, `gemini-1.5-flash`, and
  `llama-3.1-8b-instant`.

### 4.2 Cache behavior

- Namespace: `(tenant_id, model, temperature_bucket, system_prompt_hash)` where
  `temperature_bucket = round(temperature, 1)` and the system prompt hash is
  derived from system-role messages. Entries never match across namespaces.
- L1 (exact): key is SHA-256 of the normalized payload within the namespace.
  Normalization is whitespace-only and case-sensitive: `"Hello  world"` and
  `"Hello world"` are the same entry; `"hello world"` is a different entry.
- L2 (semantic): the prompt is embedded and compared by cosine similarity
  against entries in the same namespace. A hit requires similarity greater than
  or equal to the threshold, default `0.94`.
- Request headers:
  - `X-Cache-Bypass: true` skips cache read and write for that request.
  - `X-Cache-TTL: <seconds>` sets the time-to-live for an entry written by
    that request.
  - `X-Cache-Threshold: <float>` overrides the L2 threshold for that request.
- Response headers on every completion response:
  - `X-Request-ID`: unique identifier correlating response, audit record, and
    logs.
  - `X-Cache-Status`: one of `HIT-L1`, `HIT-L2`, `MISS`, `BYPASS`.
  - `X-Cache-Similarity`: cosine similarity for `HIT-L2`; `1.0` or omitted for
    other statuses.
  - `X-Provider-Used`: provider that produced the response (`mock`, `openai`,
    `gemini`, `groq`, or `cache` semantics as implemented consistently; a hit
    must not claim a live provider call happened).
  - `X-Latency-Ms`: server-side latency for the request.
  - `X-Cost-Saved-USD`: estimated provider cost avoided; the full modeled cost
    of the completion on a hit, `0` on a miss or bypass.
- A cache hit returns the stored completion content and usage figures. It must
  not call a provider and must not consume provider tokens.
- Expired entries (past TTL) are not served; they are treated as misses and may
  be evicted lazily or by a background sweep.

### 4.3 Write-side guardrails

- Before writing to L1 or L2, messages are scanned for:
  - PII patterns: email addresses, phone numbers, US SSNs, Luhn-valid payment
    card numbers, and API-key-shaped strings.
  - Prompt-injection signatures (for example instructions to ignore previous
    instructions or reveal the system prompt).
- If either scan matches, the response is still returned to the caller, but
  nothing is written to cache. The cache status remains `MISS` (or `BYPASS` if
  bypass was requested). A repeat of the same prompt is therefore a miss again.
- Guardrails are a write-side control only. They do not block the request, do
  not redact content, and are not a substitute for provider-side safety or for
  application-level PII handling. Pattern matching has false negatives; see
  `docs/THREAT_MODEL.md`.

### 4.4 Providers, failover, circuit breaker

- Providers: `mock` (deterministic, configurable latency via
  `MOCK_LATENCY_MS`, default 120 ms, supports streaming and chaos mode),
  `openai`, `gemini`, `groq`, and a generic HTTP provider, each enabled when its
  API key environment variable is set.
- Routing is by model prefix (for example `gpt-*` to OpenAI, `gemini-*` to
  Gemini, `llama-*` to Groq, `mock-llm` to mock). On provider failure the
  gateway fails over along the chain; the mock provider is the last resort only
  when `ALLOW_MOCK_FALLBACK=true` (default true for local development, and it
  must be set to `false` in any environment serving real traffic, because a
  mock answer is not a real model answer).
- Each provider has a circuit breaker: it opens after 3 consecutive failures,
  stays open for 10 seconds, then half-opens to admit a trial request. Success
  in half-open closes it; failure re-opens it. While open, requests skip that
  provider immediately instead of waiting for a timeout.
- Chaos mode per provider (admin-controlled) forces provider calls to fail, to
  exercise failover and breaker behavior in tests and demos.

### 4.5 Rate limiting and budgets

- Each API key has an RPM limit enforced with a sliding window. Exceeding it
  returns HTTP 429 with a `Retry-After` header. The request is not served from
  cache or by a provider.
- Each API key has a daily token budget. Usage accrues from provider-served
  completions; exhausting the budget returns HTTP 429 with `Retry-After`.
  Cache hits do not consume provider tokens and therefore do not accrue against
  the token budget, but they do count toward RPM.
- Limits are per key, so one tenant's key cannot consume another key's quota.

### 4.6 Admin API

All admin endpoints require header `X-Admin-Token` (environment
`ADMIN_TOKEN`, default `dev-admin-token` for local use only). Requests without
a valid token are rejected.

| Endpoint | Purpose |
| --- | --- |
| `GET /admin/analytics` | Totals, L1/L2 hits, misses, bypasses, hit ratio, cost saved/spent, latency percentiles (uncached, L1, L2), provider states. |
| `GET /admin/keys` | List keys with prefix, tenant, limits, usage, revocation state. Plaintext keys are never listed. |
| `POST /admin/keys` | Create a key `{name, tenant_id?, rpm_limit?, token_budget_daily?}`; plaintext `api_key` returned exactly once. |
| `DELETE /admin/keys/{id}` | Revoke a key; subsequent use returns 401. |
| `GET /admin/providers` | Provider name, breaker state, failure/success counts, chaos flag. |
| `POST /admin/providers/{name}/reset` | Reset breaker and counters for a provider. |
| `POST /admin/providers/{name}/chaos` | Enable or disable forced failure for a provider. |
| `GET /admin/cache/entries?limit=50` | Inspect cached entries: key, tenant, model, preview, age, TTL remaining. |
| `POST /admin/cache/purge` | Purge all entries, or only `{tenant_id}` entries; returns `{purged: int}`. |
| `GET /admin/audit?limit=50` | Recent request audit records with cache status, provider, latency, tokens, cost, cost saved. |

### 4.7 Health, metrics, demo seed

- `GET /health/live` returns `{status:"ok"}` when the process is up.
- `GET /health/ready` returns `{status, checks:{db, cache, vector}}` reflecting
  dependency health (including embedded fallbacks; see the design doc).
- `GET /metrics` returns Prometheus text including `gateway_requests_total`,
  `cache_hits_total`, `cache_latency_seconds`, `provider_failovers_total`,
  `cost_saved_usd_total`, and `circuit_breaker_state`.
- On startup with no keys present, a `demo` tenant and a key from
  `DEMO_API_KEY` (default `sk-demo-local-key-0001`) are seeded so the system is
  usable locally with zero configuration. These defaults are local-only and
  must be overridden outside a developer machine.

### 4.8 Frontend

Next.js (App Router, TypeScript, Tailwind) on port 3000 with pages `/`
(overview), `/playground`, `/keys`, and `/explorer`, dark mode, no external
fonts or images, plain `fetch` client-side, inline SVG/div charts only.

## 5. Non-functional requirements and SLO targets

These are targets for a single-region deployment with Redis, Qdrant, and
Postgres on the same network as the gateway, excluding provider latency on
misses. They are design targets to validate with load tests, not measured
production results.

| Metric | Target | Notes |
| --- | --- | --- |
| L1 hit latency | p95 < 15 ms | Auth + rate-limit check + Redis GET + response serialization. |
| L2 hit latency | p95 < 60 ms | Includes embedding the prompt and one vector search. Dominated by embedding time. |
| Miss overhead | p95 < 80 ms added | Gateway overhead excluding provider time: L1 miss, embedding, L2 search, guardrail scan, cache write. |
| Availability | 99.9% monthly | About 43 minutes of error budget per 30 days. Provider outages absorbed by failover/cache do not count if the gateway still answers; a request that fails because every provider is down does count. |
| Error rate (gateway-caused 5xx) | < 0.1% of requests | Excludes client errors (401, 429) and provider-caused failures after failover is exhausted. |
| Cache correctness | Zero cross-tenant hits | Hard requirement, not a percentile. Any occurrence is a severity-1 defect. |
| Guardrail write blocking | 100% of pattern-matched prompts not written | Measured against the implemented pattern set, not against all possible PII. |
| Audit completeness | >= 99.9% of requests have an audit record | Telemetry is asynchronous; see ADR 0004 for the loss window. |

Latency targets assume the embedding model runs locally or on a low-latency
endpoint. If embeddings are fetched from a remote API with 100+ ms latency, the
L2 target is not achievable and must be renegotiated; the design doc covers
this trade-off.

## 6. Capacity model

Explicit assumptions (change them and the conclusions change):

- A1. Traffic: 500 requests/second sustained, 1,000 rps peak, single region.
- A2. Cache hit ratio: 40% of requests (25% L1, 15% L2), 55% miss, 5% bypass.
  Hit ratio is workload-dependent; a workload of unique prompts has a 0% hit
  ratio and the gateway is then pure overhead.
- A3. Average prompt: 800 tokens; average completion: 300 tokens.
- A4. Average cached entry: prompt text plus completion text plus metadata
  approx. 4 KB in L1 (JSON); embedding vector 384 dimensions x 4 bytes
  (float32) = 1,536 bytes, plus payload metadata approx. 0.5 KB in L2.
- A5. Default TTL: 24 hours. Unique cacheable prompts arriving per day:
  misses that pass guardrails approx. 500 x 0.55 x 86,400 x 0.95 approx.
  22.6 million/day at sustained load. That number is the input that breaks
  first; see storage math.
- A6. Provider miss latency: 800 ms median. Mock latency locally: 120 ms.

### 6.1 Throughput and concurrency (Little's law)

In-flight requests = arrival rate x latency.

- Hits: 500 x 0.40 = 200 rps at approx. 30 ms average = approx. 6 in flight.
- Misses: 500 x 0.55 = 275 rps at approx. 880 ms (provider + overhead) =
  approx. 242 in flight. Misses dominate concurrency, connection pools, and
  memory. The gateway must be fully asynchronous; a thread-per-request design
  would need 250+ threads just for provider waits at this load.
- Provider egress at sustained load: 275 rps x 1,100 tokens = approx. 300k
  tokens/second sent to providers. Provider rate limits, not gateway CPU, are
  the likely ceiling; the 40% hit ratio is what keeps this number down.

### 6.2 Storage

- If every cacheable miss were retained for the full 24 h TTL at sustained
  load, L1 would hold approx. 22.6M entries x 4 KB = approx. 90 GB, and L2
  approx. 22.6M x 2 KB = approx. 45 GB before index overhead (HNSW adds
  roughly 1.5-2x the raw vector size). That is not a sane single-node Redis or
  Qdrant deployment.
- Conclusion: at this traffic level, TTL alone does not bound storage. The
  deployment must also cap entries (Redis `maxmemory` with an eviction policy
  such as `allkeys-lru`, and a Qdrant collection size budget with periodic
  purge of expired points), or shorten TTL. With a 2M-entry cap: L1 approx.
  8 GB, L2 approx. 4-6 GB including index. Eviction under pressure degrades
  hit ratio, not correctness, because a missing entry is just a miss.
- At demo/small scale (10 rps, 40% hits), unique entries per day approx.
  10 x 0.55 x 86,400 x 0.95 approx. 450k/day worst case, and far fewer for
  repetitive workloads; the embedded in-memory/SQLite fallbacks are adequate
  here, which is why they exist (see design doc section 9).

### 6.3 Cost model

- Cost is modeled from a per-1k-token price table in code, split into prompt
  and completion prices per model. `cost_saved` on a hit equals the full
  modeled cost of serving that completion from the provider.
- Illustrative math with A1-A3 and a blended $0.50 per 1k tokens: uncached
  spend would be 500 rps x 1.1k tokens x $0.50/1k = $0.275/second =
  approx. $23,800/day. A 40% hit ratio saves approx. $9,500/day before gateway
  infrastructure and embedding costs. These figures illustrate the model; real
  savings depend entirely on the price table and the achieved hit ratio.
- Embedding cost: if embeddings are computed by a paid API per miss and per L2
  lookup, that cost is charged against savings in honest accounting. A local
  embedding model avoids per-call cost at the price of gateway CPU/GPU.

### 6.4 Scaling limits of this design

- The gateway tier is stateless (state in Redis/Qdrant/Postgres) and scales
  horizontally behind a load balancer, except when running on embedded
  fallbacks, which are single-instance only.
- Redis and Qdrant are the first stateful bottlenecks. Sharding by tenant is
  the natural next step because namespaces already partition by tenant.
- Rate limiting must be atomic across replicas (Redis Lua), otherwise the
  effective limit multiplies by replica count.

## 7. Non-goals

- Not a general LLM application framework: no prompt templating, chains,
  agents, tools/function calling, or retrieval-augmented generation.
- Not a billing system: cost figures are estimates from a static price table,
  not invoices. No payment processing, invoicing, or per-tenant billing export.
- Not a content moderation system: guardrails only decide whether to cache;
  they do not block, redact, or classify responses.
- Not a PII redaction or data-loss-prevention product: pattern matching will
  miss obfuscated or unstructured PII.
- No fine-tuning, model hosting, or GPU inference. Providers are external,
  except the deterministic mock used for local development and tests.
- No multi-region active-active replication, no cross-region cache coherence.
- No guarantee that a semantic hit is semantically correct. A threshold of
  0.94 reduces, but does not eliminate, false hits where a similar prompt
  needed a different answer. Callers who cannot tolerate this must use bypass
  or a higher threshold.
- No support for non-chat modalities (images, audio, embeddings API passthrough)
  in Phase 1.
- The frontend is an operator console, not a customer-facing product surface.

## 8. Acceptance criteria (Phase 1)

- The pytest unit+integration suite passes against the contract API:
  L1 exact hit, L2 semantic hit on a near-identical paraphrase, tenant
  isolation, cache bypass, provider chaos failover, circuit breaker
  transitions, invalid key 401, RPM limiting 429, PII write-side blocking, and
  prompt-injection write-side blocking.
- Health, models, metrics, and admin endpoints behave as specified in
  section 4.
- The system runs locally with zero external services (embedded fallbacks) and
  with Redis/Qdrant/Postgres when they are configured, with identical API
  behavior in both modes.

# System Design RFC: LLM Semantic Cache Gateway

Status: Phase 1 design. Companion documents: `docs/PRD.md` (requirements and
SLO targets), `docs/ADRs/` (decisions), `docs/THREAT_MODEL.md` (STRIDE
analysis), `CONTRACT.md` (exact API surface; where this document and the
contract disagree, the contract wins).

## 1. Context and goals

The gateway sits between applications and LLM providers. It must answer
repeated prompts from cache (exact and semantic), isolate tenants from each
other, refuse to cache sensitive or adversarial prompts, absorb provider
failures with failover and circuit breakers, enforce per-key quotas, and
account for cost saved. It must also run on a laptop with no external services
for development, demos, and tests, and scale to a multi-replica deployment
backed by Redis, Qdrant, and Postgres without API changes.

Design targets (from the PRD): L1 hit p95 < 15 ms, L2 hit p95 < 60 ms, 99.9%
availability. These are targets, not measurements.

## 2. Architecture

```mermaid
flowchart LR
    Client[Application client] -->|POST /v1/chat/completions| GW[Gateway API<br/>FastAPI, port 8000]
    Admin[Operator / frontend<br/>Next.js, port 3000] -->|/admin/* + X-Admin-Token| GW
    GW --> Auth[Auth + tenant resolution]
    Auth --> RL[Rate limiter<br/>RPM sliding window + token budget]
    RL --> L1[(L1 exact cache<br/>Redis or in-memory)]
    RL --> L2[(L2 semantic cache<br/>Qdrant or in-memory vectors)]
    GW --> Guard[Write-side guardrails<br/>PII + injection scan]
    GW --> Router[Provider router +<br/>circuit breakers]
    Router --> Mock[Mock provider]
    Router --> OpenAI[OpenAI]
    Router --> Gemini[Gemini]
    Router --> Groq[Groq / generic HTTP]
    GW --> DB[(Postgres or SQLite<br/>tenants, keys, audit)]
    GW -->|async telemetry queue| DB
    GW --> Metrics[/GET /metrics<br/>Prometheus/]
```

Components:

- **Gateway API**: stateless HTTP service. All shared state lives in the data
  stores below, which is what makes horizontal scaling possible. On embedded
  fallbacks the process holds state itself and is single-instance (section 9).
- **Auth**: resolves `Authorization: Bearer <key>` to a tenant and key record.
  Keys are stored hashed (SHA-256) with a visible prefix for identification;
  plaintext is returned once at creation and never stored or listed.
- **Rate limiter**: per-key RPM sliding window plus daily token budget,
  enforced atomically (Redis Lua script, section 6; in-process equivalent on
  the embedded path).
- **L1 exact cache**: Redis hash/string entries with TTL, keyed by namespace
  plus payload hash.
- **L2 semantic cache**: Qdrant collection of prompt embeddings with payload
  filters for namespace fields.
- **Guardrails**: regex/pattern scan (email, phone, SSN, Luhn-valid card,
  API-key shapes, injection signatures) executed before any cache write.
- **Provider router**: selects provider by model prefix, applies per-provider
  circuit breaker, fails over down the chain, mock last only if
  `ALLOW_MOCK_FALLBACK=true`.
- **Telemetry**: request audit records and cost attribution are written
  asynchronously off the request path (ADR 0004).
- **Frontend**: Next.js operator console (overview, playground, keys,
  explorer) talking to the admin and chat APIs with plain `fetch`.

## 3. Request lifecycle

```mermaid
sequenceDiagram
    participant C as Client
    participant G as Gateway
    participant R as Redis (L1 + rate limit)
    participant Q as Qdrant (L2)
    participant P as Provider chain
    participant D as Postgres (keys/audit)

    C->>G: POST /v1/chat/completions (Bearer key, optional X-Cache-*)
    G->>D: resolve key hash -> tenant, limits, revoked?
    alt unknown or revoked key
        G-->>C: 401
    end
    G->>R: Lua rate-limit check (RPM window, token budget)
    alt over limit
        G-->>C: 429 + Retry-After
    end
    alt X-Cache-Bypass: true
        G->>P: call provider (breaker-checked, failover)
        P-->>G: completion
        G-->>C: 200, X-Cache-Status: BYPASS (no cache read or write)
    else cache enabled
        G->>R: GET L1 key (namespace + payload SHA-256)
        alt L1 hit
            G-->>C: 200, X-Cache-Status: HIT-L1, X-Cost-Saved-USD = full cost
        else L1 miss
            G->>G: embed prompt
            G->>Q: vector search, namespace filter, threshold (default 0.94)
            alt L2 hit (cosine >= threshold)
                G-->>C: 200, X-Cache-Status: HIT-L2, X-Cache-Similarity
            else L2 miss
                G->>P: call provider (breaker-checked, failover)
                P-->>G: completion
                G->>G: guardrail scan of messages
                alt scan clean
                    G->>R: SET L1 entry with TTL
                    G->>Q: upsert embedding + payload
                else PII or injection detected
                    G->>G: skip cache write entirely
                end
                G-->>C: 200, X-Cache-Status: MISS
            end
        end
    end
    G-)D: async audit record + cost attribution
```

Ordering notes:

- Auth and rate limiting run before cache lookup. A revoked key or an
  over-limit key must not be able to read cached content. This also means
  cache hits count toward RPM, which prevents using the cache as an
  unmetered amplification path.
- L1 is checked before embedding is computed, so exact hits never pay
  embedding cost. This is the main reason for the two-tier split (ADR 0001).
- The guardrail scan runs on the write path only, after the provider answers.
  The caller always gets a response; the scan only decides whether the
  exchange may be stored and later replayed to (the same tenant's) future
  requests.
- Streaming responses follow the same decision path. On a hit, stored content
  is replayed as `chat.completion.chunk` SSE events ending with `[DONE]`; on a
  miss, provider chunks are forwarded as they arrive and the assembled
  completion is what gets cached (subject to guardrails).

## 4. Namespacing and cache keys

Every cache entry lives in a namespace:

```
namespace = (tenant_id, model, temperature_bucket, system_prompt_hash)
temperature_bucket = round(temperature, 1)   # default temperature if omitted
system_prompt_hash = SHA-256 of concatenated system-role message contents
```

Rationale: the same user prompt under a different system prompt, model, or
temperature is a different question and must not share an answer. Tenant is
first in the namespace so that isolation is structural, not a filter that can
be forgotten (ADR 0003).

L1 key derivation:

```
normalized = messages with whitespace collapsed/trimmed, case preserved
payload_hash = SHA-256(model + temperature_bucket + normalized messages)
```

Normalization is whitespace-only and case-sensitive by contract: `"Hello
world"` and `"hello world"` are different entries. This trades a small amount
of hit ratio for predictability; case folding would conflate prompts where
case carries meaning (code, names, acronyms).

## 5. Data model (Postgres / SQLite)

```mermaid
erDiagram
    TENANTS ||--o{ API_KEYS : owns
    TENANTS ||--o{ REQUEST_AUDIT : generates
    API_KEYS ||--o{ REQUEST_AUDIT : authorizes
    TENANTS ||--o{ CACHE_ENTRY_META : scopes

    TENANTS {
        string id PK
        string name
        timestamp created_at
    }
    API_KEYS {
        string id PK
        string tenant_id FK
        string name
        string key_hash "SHA-256 of plaintext, unique"
        string key_prefix "display only, e.g. sk-abc1"
        int rpm_limit
        int token_budget_daily
        int tokens_used_today
        date usage_date "reset marker for daily budget"
        boolean revoked
        timestamp created_at
    }
    REQUEST_AUDIT {
        string request_id PK
        string tenant_id FK
        string api_key_id FK
        string model
        string cache_status "HIT-L1 | HIT-L2 | MISS | BYPASS"
        string provider
        int latency_ms
        int prompt_tokens
        int completion_tokens
        numeric cost_usd
        numeric cost_saved_usd
        timestamp created_at
    }
    CACHE_ENTRY_META {
        string cache_key PK "L1 key or L2 point id"
        string tenant_id FK
        string model
        string preview "truncated prompt preview for explorer"
        timestamp created_at
        timestamp expires_at
    }
```

Notes:

- `CACHE_ENTRY_META` is an index for the admin explorer and purge accounting;
  the authoritative cached payload lives in Redis/Qdrant (or the embedded
  stores). If metadata and payload disagree, payload stores win for serving
  and metadata is reconciled by purge/expiry sweeps.
- Audit rows intentionally store no prompt or completion text. They record
  shape and cost, not content, so the audit log does not become a second copy
  of tenant data. The explorer preview is truncated and tenant-scoped.
- `tokens_used_today` plus `usage_date` implements the daily budget reset
  without a cron job: on first use on a new date, usage resets to zero.
- The same schema runs on SQLite for the embedded fallback (section 9) and
  Postgres for multi-replica deployments. Column types above are logical;
  `numeric` costs are stored as integer micro-USD or fixed-point decimal to
  avoid float drift in aggregates.

## 6. Redis key scheme and rate-limit Lua script

### 6.1 Key scheme

| Key pattern | Type | TTL | Purpose |
| --- | --- | --- | --- |
| `l1:{tenant_id}:{model}:{temp_bucket}:{sys_hash}:{payload_hash}` | string (JSON completion + usage + created_at) | entry TTL (default 24 h, `X-Cache-TTL` override) | L1 exact entry |
| `rl:rpm:{api_key_id}` | sorted set (member = request id, score = epoch ms) | window length + slack | Sliding-window RPM limiter |
| `rl:tokens:{api_key_id}:{yyyy-mm-dd}` | string counter | 48 h | Daily token budget accounting mirror |
| `cb:{provider}` | hash `{state, failures, opened_at}` | none | Circuit breaker state shared across replicas |
| `chaos:{provider}` | string `0`/`1` | none | Admin chaos toggle shared across replicas |

Tenant and model appear in the L1 key itself, so a keyspace scan or a purge by
pattern (`l1:{tenant_id}:*`) is tenant-scoped by construction. Purge uses
`SCAN` with a match pattern, never `KEYS`, to avoid blocking Redis.

Eviction: Redis is configured with `maxmemory` and `allkeys-lru` so cache
growth is bounded (see PRD section 6.2). Rate-limit and breaker keys are small
and hot; if eviction pressure ever threatens them, they belong in a separate
Redis database/instance from the cache. That separation is the first hardening
step when leaving single-node deployment.

### 6.2 Sliding-window rate limit (Lua)

The check-and-record step must be atomic; a read-then-write from application
code races under concurrency and across replicas. One Lua script performs:
prune expired window entries, count, decide, and record.

```lua
-- KEYS[1] = rl:rpm:{api_key_id}
-- ARGV[1] = now_ms, ARGV[2] = window_ms (60000), ARGV[3] = rpm_limit,
-- ARGV[4] = request_id (unique member)
local now = tonumber(ARGV[1])
local window_start = now - tonumber(ARGV[2])
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', window_start)
local count = redis.call('ZCARD', KEYS[1])
if count >= tonumber(ARGV[3]) then
  -- oldest entry determines when a slot frees up
  local oldest = redis.call('ZRANGE', KEYS[1], 0, 0, 'WITHSCORES')
  local retry_after_ms = 0
  if oldest[2] then
    retry_after_ms = (tonumber(oldest[2]) + tonumber(ARGV[2])) - now
  end
  return {0, retry_after_ms}
end
redis.call('ZADD', KEYS[1], now, ARGV[4])
redis.call('PEXPIRE', KEYS[1], tonumber(ARGV[2]) + 1000)
return {1, 0}
```

Return `{allowed, retry_after_ms}`; the gateway maps a denial to HTTP 429 with
`Retry-After: ceil(retry_after_ms / 1000)`. The daily token budget is checked
against the key record before the provider call (projected usage) and settled
with actual usage afterwards via `INCRBY` on `rl:tokens:...` mirrored to the
database asynchronously. A request that would exceed the budget is rejected
with 429 before any provider spend.

On the embedded fallback the same algorithm runs in-process under a lock with
a deque of timestamps per key; semantics are identical for a single instance.

## 7. Qdrant collection schema (L2)

One collection, `semantic_cache`, with payload-based namespace filtering.
Separate collections per tenant were rejected: tenant count is unbounded, and
collection-per-tenant makes operations and upgrades painful. Isolation is
enforced by mandatory payload filters on every search and by including tenant
in point identity (ADR 0003); the threat model covers filter-bypass risk.

```jsonc
{
  "collection": "semantic_cache",
  "vectors": {
    "size": 384,            // must match configured embedding model dimension
    "distance": "Cosine"
  },
  "payload_schema": {
    "tenant_id":          { "type": "keyword", "index": true },
    "model":              { "type": "keyword", "index": true },
    "temperature_bucket": { "type": "float",   "index": true },
    "system_prompt_hash": { "type": "keyword", "index": true },
    "l1_key":             { "type": "keyword" },
    "completion":         { "type": "text" },   // stored answer payload
    "prompt_tokens":      { "type": "integer" },
    "completion_tokens":  { "type": "integer" },
    "created_at":         { "type": "integer" }, // epoch seconds
    "expires_at":         { "type": "integer", "index": true }
  }
}
```

Search contract:

- Filter: `tenant_id == caller tenant AND model == requested model AND
  temperature_bucket == bucket AND system_prompt_hash == hash AND
  expires_at > now`. All five conditions are mandatory; there is no code path
  that searches without the tenant condition.
- `limit: 1`, `score_threshold: threshold` (default 0.94, or
  `X-Cache-Threshold` override). A returned point is a hit; its score is
  reported as `X-Cache-Similarity`.
- Point ID is derived deterministically from the L1 key (UUIDv5-style), so
  re-writing the same prompt upserts instead of duplicating, and purge can
  delete by payload filter (`tenant_id`) or by ID.
- Expired points are excluded by the `expires_at` filter at search time and
  removed by a periodic sweep; correctness never depends on the sweep running.
- Vector dimension is a deployment constant tied to the embedding model
  (384 for a MiniLM-class local model). Changing embedding models requires a
  new collection and a cold cache; mixing dimensions or models in one
  collection would produce meaningless similarities.

Embedding choice: a local embedding model keeps L2 latency inside the 60 ms
p95 target and avoids per-call cost, at the price of gateway CPU. A remote
embedding API adds network latency and a dependency whose outage disables L2
(the gateway then degrades to L1 + provider; see failure matrix). The
threshold default of 0.94 is deliberately conservative: semantic false hits
return a wrong answer confidently, which is worse than a miss. Callers may
lower it per request with `X-Cache-Threshold` when their workload tolerates
looser matching, accepting that trade-off explicitly. Cosine alone cannot
separate near-misses that differ only in a number, entity, or opposite
intent ("enable" vs "disable", "March 3" vs "March 30"), so every L2
candidate also passes a deterministic guard (`app/semantic_guard.py`):
number, capitalized-entity, antonym, or negation mismatch blocks the hit.
`evals/cache_eval.py` measures the combined decision over 58 labeled
pairs and gates CI on false-positive rate <= 2% at the 0.94 default
(measured 0.000 with the hashed fallback; recall 0.552 at 0.94, 0.621 at
0.90 -- the conservative default trades recall for correctness).

## 8. Provider routing, failover, circuit breaker

- Route by model prefix: `gpt-*` -> openai, `gemini-*` -> gemini, `llama-*` ->
  groq, `mock-llm` -> mock, other models -> generic HTTP provider if
  configured. A provider without a configured API key is skipped in the chain.
- Failover: on timeout, connection error, or provider 5xx, try the next
  provider in the chain. Mock is appended last only when
  `ALLOW_MOCK_FALLBACK=true`. If every provider fails or is circuit-open, the
  gateway returns 502 with the request id; it never fabricates an answer.
- Circuit breaker per provider (ADR 0002): closed -> open after 3 consecutive
  failures; open for 10 s (requests skip the provider immediately); half-open
  admits one trial; success closes and resets the counter, failure re-opens
  for another 10 s. Admin `reset` forces closed and zeroes counters; admin
  `chaos` forces failures to exercise this machinery.
- Provider timeouts are bounded (connect and read) so a hung provider cannot
  hold gateway concurrency hostage; the timeout budget is part of the miss
  latency budget in the PRD.

## 9. Native embedded fallbacks (no Redis / Qdrant / Postgres)

### 9.1 What runs instead

When external services are not configured or not reachable at startup, the
gateway substitutes embedded implementations behind the same internal
interfaces:

| Concern | External mode | Embedded fallback |
| --- | --- | --- |
| L1 exact cache | Redis strings with TTL | In-process dict `key -> (payload, expires_at)` with lazy expiry on read and a periodic sweep; bounded by a max-entry cap with LRU eviction. |
| L2 semantic cache | Qdrant HNSW index | In-process list of `(vector, payload)` with brute-force cosine scan filtered by namespace; same threshold semantics. |
| Keys, tenants, audit | Postgres | SQLite database file in WAL mode, same schema (section 5). |
| Rate limiting | Redis Lua sliding window | In-process deque of timestamps per key under a lock; same window math. |
| Breaker / chaos state | Redis hashes | In-process state objects. |

Selection is by configuration: if Redis/Qdrant/Postgres connection settings
are provided, they are used; otherwise the embedded path is used. Each store
falls back independently (for example Redis present but Qdrant absent gives
Redis L1 plus in-memory L2). `GET /health/ready` reports each check (`db`,
`cache`, `vector`) so an operator can see which mode each subsystem is in; an
embedded store that is functioning reports ready, because for local/demo use
it is ready. Deployments that must not silently degrade should alert on the
reported mode, not only on readiness.

### 9.2 Rationale

- **Zero-dependency local run.** The demo seed (demo tenant, demo key, mock
  provider) plus embedded stores means `one process, no services` is a working
  system. That is what makes the integration suite, the frontend demo, and a first-run
  evaluation possible without Docker or cloud accounts.
- **Identical API behavior.** Fallbacks implement the same interfaces and
  semantics (namespaces, TTL, threshold, guardrails, limits), so tests written
  against the embedded path exercise the same contract as production mode.
  Behavior differences are performance and durability, not API shape.
- **Failure isolation in small deployments.** A single-instance deployment
  (internal tool, small team) can run embedded stores deliberately and accept
  the limits below, rather than operating three extra services.

### 9.3 Limits (explicit, not hidden)

- **Single instance only.** In-memory L1/L2, rate-limit windows, and breaker
  state are per-process. Running two replicas on embedded fallbacks gives two
  divergent caches, double the effective RPM limit, and independent breakers.
  Multi-replica deployment requires Redis/Qdrant/Postgres.
- **Durability.** In-memory cache content is lost on restart (cold cache; a
  correctness non-issue, a hit-ratio issue). SQLite data (keys, audit)
  survives restart if the file is on persistent disk. Audit records still in
  the async telemetry queue at crash time are lost (ADR 0004).
- **L2 scale.** Brute-force cosine is O(N x d) per lookup. At 10k entries x
  384 dims that is 3.8M multiply-adds per request, fine in numpy; at 1M
  entries it is not viable and Qdrant is required. The embedded L2 therefore
  has a conservative entry cap with eviction.
- **Memory bound.** L1 dict and L2 list share process memory with request
  handling. Entry caps must be set so cache growth cannot OOM the gateway;
  eviction degrades hit ratio only.
- **SQLite concurrency.** WAL mode allows concurrent readers with one writer;
  audit writes are batched through the telemetry queue to avoid writer
  contention. This is adequate at demo/small scale and is the first thing to
  outgrow.

Migration path: point configuration at Redis/Qdrant/Postgres and restart.
Keys and audit history can be migrated from SQLite to Postgres with a dump;
cache content is not migrated (it rebuilds from traffic).

## 10. Failure-mode matrix

| Failure | Detection | Gateway behavior | Client sees | Recovery |
| --- | --- | --- | --- | --- |
| Redis (L1/rate limit) unreachable | Connection error / timeout on cache or Lua call | L1 treated as miss; L2 and provider still serve. Rate limiting falls back to in-process window (per-replica) rather than failing open silently or rejecting all traffic. | Normal responses; hit ratio drops; `X-Cache-Status` shows fewer `HIT-L1`. | Automatic when Redis returns; entries written during outage exist only in L2. |
| Qdrant unreachable | Search/upsert error | L2 skipped; L1 and provider serve. Writes go to L1 only. | Normal responses; no `HIT-L2`. | Automatic; L2 repopulates from new writes. |
| Postgres unreachable | Key lookup / audit write error | Auth cannot verify unknown keys: fail closed with 503 rather than serving unauthenticated. Audit writes queue in memory up to a bound, then drop with a metric increment. | 503 for requests whose key cannot be verified. | Automatic on reconnect; queued audit records flush. |
| Embedding model/API failure | Embed call error/timeout | L2 skipped for that request; L1 and provider serve. | Normal response, `MISS` or `HIT-L1`. | Next request retries embedding. |
| Primary provider 5xx/timeout | Provider client error | Failover to next provider in chain; failure counted toward breaker. | Normal response; `X-Provider-Used` names the provider that answered. | Breaker half-opens after 10 s. |
| All providers down / breakers open | Chain exhausted | No fabricated answer. Cache hits still served (they need no provider). | 502 with `X-Request-ID` for misses; hits unaffected. | Providers recover; admin reset can force breaker closed. |
| Mock fallback enabled in production by mistake | Config review; `X-Provider-Used: mock` on real models | Requests answered by deterministic mock instead of a real model. This is a configuration hazard, called out in PRD 4.4. | Plausible-looking but fake answers. | Set `ALLOW_MOCK_FALLBACK=false`; purge cache entries written from mock answers. |
| Cache poisoning attempt (adversarial prompt) | Guardrail scan on write | Injection/PII-matching exchanges are never written, so they cannot be replayed. Within-tenant semantic false hits remain possible; threshold and namespace bound the blast radius. | Attacker gets their own answer; other requests unaffected. | Purge tenant cache via admin if needed. |
| Redis memory pressure | `maxmemory` reached | `allkeys-lru` evicts coldest entries. | Hit ratio degrades; no errors. | Raise memory, shorten TTL, or cap entries (PRD 6.2). |
| Gateway process crash (embedded mode) | Process supervisor | In-memory cache lost; SQLite keys/audit survive; queued telemetry lost. | Brief unavailability; cold cache after restart. | Restart; cache rebuilds from traffic. |
| Clock skew between replicas | TTL/window anomalies | Sliding windows and TTLs use server time per store (Redis scores, Qdrant `expires_at`); skew shifts effective windows slightly. | Minor limit/TTL inaccuracy. | NTP; bounded impact by design. |
| Admin token leaked | Audit review | Attacker can create/revoke keys, purge cache, toggle chaos. Admin API is therefore network-restricted in real deployments; default token is local-only. | Potential outage (chaos/purge) or unauthorized keys. | Rotate `ADMIN_TOKEN`, revoke unknown keys, review audit. |

## 11. Observability

- `GET /metrics` (Prometheus): `gateway_requests_total`,
  `cache_hits_total`, `cache_latency_seconds`, `provider_failovers_total`,
  `cost_saved_usd_total`, `circuit_breaker_state`, labeled by model, cache
  status, and provider where applicable. Labels never include tenant prompt
  content or API keys; tenant label cardinality is bounded or omitted to avoid
  metric explosion.
- `GET /admin/analytics`: aggregates for the frontend (totals, hit ratio,
  cost saved/spent, latency percentiles by path, provider states).
- `GET /admin/audit`: per-request records keyed by `X-Request-ID`.
- Logs are structured, include request id and cache status, and must not log
  prompt/completion content or plaintext keys at info level.

## 12. Trade-offs and alternatives considered

- **Two-tier L1+L2 vs semantic-only**: semantic-only pays embedding + vector
  search on every request, including exact repeats, which are the cheapest
  wins. L1-first makes exact hits a single Redis GET (ADR 0001). Cost: two
  stores to keep consistent; mitigated by writing both on miss and treating
  either tier independently on read.
- **Threshold 0.94 default**: higher threshold means fewer false hits and
  lower hit ratio. 0.94 is conservative because a false hit is a wrong answer,
  while a miss is only a slower, costlier right answer. Per-request override
  lets callers choose.
- **Write-side guardrails vs blocking requests**: blocking PII/injection
  prompts outright would break legitimate uses (a user may paste their own
  email into a prompt to their own tenant's application). Refusing to cache
  removes the cross-request leakage risk while keeping the API usable
  (ADR 0003).
- **Async telemetry vs synchronous audit**: synchronous audit adds database
  latency to every hit and couples availability to Postgres. Async keeps hits
  fast; the cost is a small loss window on crash (ADR 0004).
- **One Qdrant collection with payload filters vs collection per tenant**:
  filters scale to many tenants and keep operations simple; the risk is a
  missing filter leaking across tenants, mitigated by making the namespace
  filter construction a single shared code path with tests (ADR 0003).
- **Embedded fallbacks vs requiring services**: requiring Redis/Qdrant/
  Postgres everywhere would make local evaluation and CI heavier and would
  not change API behavior. Embedded fallbacks cost extra implementation
  surface and single-instance limits, documented in section 9.
- **Fail-closed auth on DB outage vs cached key verification**: serving from
  a cached key snapshot during a Postgres outage would improve availability
  but would also keep revoked keys working. Phase 1 fails closed; revisit if
  availability data demands it.

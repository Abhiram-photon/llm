# Threat Model: LLM Semantic Cache Gateway

Scope: the gateway API (port 8000), admin API, frontend console (port 3000),
and data stores (Redis, Qdrant, Postgres, or embedded in-memory/SQLite
fallbacks). Out of scope: provider-side security, the client application's
own auth, and physical/host security. Mitigations below map to features in
`CONTRACT.md`; residual risks are stated explicitly. Pattern-based guardrails
reduce risk, they do not eliminate it.

## 1. Assets

| Asset | Why it matters |
| --- | --- |
| Cached prompts/answers (L1 payloads, L2 vectors + payloads) | Derived from tenant traffic; cross-tenant disclosure is the core failure. Embeddings can leak information about the source text and are treated as tenant data. |
| API keys (plaintext at creation; hashes at rest) | Bearer credential: possession equals tenant identity, quota, and cache access. |
| Admin token | Full control: create/revoke keys, purge cache, toggle provider chaos. |
| Provider API keys (env) | Direct financial value; abuse spends the operator's provider budget. |
| Audit records and cost data | Reveal tenant usage patterns, models, volumes, spend. No prompt content by design. |
| Availability of the gateway | It is in the request path for every completion, cached or not. |
| Integrity of cached answers | A poisoned entry serves attacker-chosen content to later matching requests. |

## 2. Trust boundaries

1. Client -> gateway: untrusted prompts, untrusted headers
   (`X-Cache-Bypass`, `X-Cache-TTL`, `X-Cache-Threshold`), bearer key auth.
2. Gateway -> providers: prompts leave the operator's boundary; provider
   responses are untrusted content that may be cached and replayed.
3. Operator/frontend -> admin API: `X-Admin-Token` auth; the frontend holds
   the token client-side in Phase 1, so the console is a local/operator tool,
   not a public surface.
4. Gateway -> data stores: trusted network assumed; Redis/Qdrant/Postgres are
   not exposed to clients. Anyone with direct store access bypasses tenant
   isolation, so store credentials and network policy are part of the model.
5. Embedded mode: stores are in-process/SQLite file; the boundary collapses
   to host/process security. Acceptable locally, not a multi-tenant
   production posture.

## 3. STRIDE analysis

| # | Category | Threat | Mitigation (contract feature) | Residual risk |
| --- | --- | --- | --- | --- |
| S1 | Spoofing | Attacker uses a stolen/guessed API key as the tenant. | Keys are high-entropy, stored as SHA-256 hashes with display prefix only, plaintext shown once at creation (`POST /admin/keys`); revocation via `DELETE /admin/keys/{id}` takes effect on next request (401). Demo key default is documented local-only and must be overridden via `DEMO_API_KEY`. | Bearer keys have no expiry or IP binding in Phase 1; a leaked key works until revoked. Rotation is manual. |
| S2 | Spoofing | Attacker calls admin API without/with guessed token. | `X-Admin-Token` required on all `/admin/*`; default `dev-admin-token` is local-only, override via `ADMIN_TOKEN`. | Single shared token, no per-operator identity or MFA. Must be network-restricted outside local use. Frontend exposes it client-side by design for local operation. |
| T1 | Tampering | Cross-tenant cache poisoning: tenant A plants an entry that tenant B later receives. | Namespace `(tenant_id, model, temperature_bucket, system_prompt_hash)` is structural: tenant is in the L1 key and a mandatory L2 payload filter (ADR 0003). No read path exists without the caller's tenant. Tested by the tenant-isolation integration test. | Depends on namespace construction being the single shared code path; a future endpoint that reads cache differently must reuse it. Direct data-store access bypasses this entirely. |
| T2 | Tampering | Within-tenant poisoning: adversarial prompt stores attacker-chosen answer replayed to semantically similar later prompts. | Write-side guardrails refuse to cache prompt-injection signatures; threshold default 0.94 limits how loose a match can be; per-request `X-Cache-Threshold`/`X-Cache-Bypass` for sensitive callers; tenant-scoped purge for incident response. | Rephrased injections can evade signatures; a benign-looking prompt can still cache a bad provider answer. Semantic false hits remain possible (see section 4.4). |
| T3 | Tampering | Header manipulation: extreme `X-Cache-Threshold` (near 0) to force loose matches, or huge `X-Cache-TTL` to pin entries. | Headers only affect the caller's own tenant namespace; threshold/TTL values are validated and clamped to sane ranges server-side; bypass cannot read or write another tenant's entries. | A tenant can still degrade its own answer quality with a low threshold; that is their explicit choice, visible via `X-Cache-Similarity`. |
| R1 | Repudiation | Tenant disputes usage/cost; operator cannot attribute requests. | Every response carries `X-Request-ID`; async audit records tenant, key, model, cache status, provider, tokens, cost, cost saved (`GET /admin/audit`, `GET /admin/analytics`). | Async telemetry has a crash loss window (ADR 0004); audit is estimates-grade, not billing-grade evidence. |
| I1 | Information disclosure | PII in a prompt is cached and replayed to a later matching request (possibly a different end user of the same tenant). | Write-side PII scan (email, phone, SSN, Luhn-valid card, API-key patterns) blocks cache writes; response still served, status stays `MISS`; repeat prompt misses again (integration-verified). Audit records store no prompt content. | Pattern matching misses obfuscated/unstructured PII. Prompts still transit to the provider on a miss. Tenants must not treat the gateway as a DLP control. |
| I2 | Information disclosure | Cache existence/timing oracle: response latency and `X-Cache-Status` reveal whether a prompt (or near-duplicate) was asked before within the tenant. | Namespace isolation confines the oracle to the caller's own tenant. Status headers are a deliberate product feature for debuggability. | Within-tenant oracle remains: one user of a tenant application can probe what others asked. Tenants needing per-user isolation should use separate tenants/keys per user cohort or bypass. |
| I3 | Information disclosure | Cache explorer / admin entries leak prompt previews. | Admin auth required; previews are truncated; entries are tenant-labeled and purge is tenant-scopable. | Anyone with the admin token sees all tenants' previews. Admin token handling is the control; see S2. |
| I4 | Information disclosure | Logs/metrics leak prompts or keys. | Logs are structured with request id and cache status, no prompt/completion content or plaintext keys at info level; Prometheus labels exclude content and keys. | Debug logging in a future change could reintroduce this; keep the rule in code review. |
| D1 | Denial of service | Request flood exhausts gateway/provider quota. | Per-key RPM sliding window (atomic Redis Lua; in-process equivalent embedded) plus daily token budget; 429 with `Retry-After`; auth and rate limit run before cache/provider work, and hits count toward RPM so the cache is not an unmetered path. | Limits are per key; an attacker with many keys (or no key, flooding auth) still needs edge controls (load balancer/WAF) outside Phase 1 scope. |
| D2 | Denial of service | Cache stuffing: unique prompts fill Redis/Qdrant, evicting useful entries or exhausting memory. | TTL on every entry (default 24 h), Redis `maxmemory` + `allkeys-lru`, embedded entry caps with LRU eviction, admin purge. Eviction degrades hit ratio, not correctness. | A determined tenant can still churn its namespace and depress hit ratio; per-tenant entry quotas are future work. |
| D3 | Denial of service | Slow/hanging provider ties up gateway concurrency. | Bounded provider timeouts, circuit breaker opens after 3 consecutive failures for 10 s, failover to next provider; cache hits bypass providers entirely. | If all providers hang, misses queue until timeout; 502 after chain exhaustion is the designed outcome. |
| D4 | Denial of service | Oversized prompts/embeddings blow up memory or embedding cost. | Request size and `max_tokens` bounds enforced at the API layer; embedding input is the prompt only, computed once per L2 lookup. | Exact limits are deployment configuration; operators must set them for their workload. |
| E1 | Elevation of privilege | Tenant key used to reach admin functions. | Separate credential types: bearer API keys cannot call `/admin/*`; admin requires `X-Admin-Token`. Key creation/revocation/chaos/purge are admin-only. | Shared admin token (S2) is the weak point; no role separation in Phase 1. |
| E2 | Elevation of privilege | Prompt injection against the gateway itself (instructions in prompt alter gateway behavior, e.g. reveal system prompt or other tenants' data). | Gateway treats messages as data: routing, namespace, and guardrail decisions never parse prompt instructions. System prompt is part of the namespace hash, so a different system prompt cannot read another's entries. Injection signatures block caching of such exchanges. | Injection against the provider/model output remains possible and is the application/provider's responsibility; the gateway only prevents caching/replay. |

## 4. Focused abuse cases

### 4.1 Cross-tenant cache poisoning

Attack: tenant A sends a crafted prompt hoping tenant B's similar prompt hits
A's entry. Defense is structural namespacing (T1): B's lookup key and vector
filter contain B's tenant id, so A's entry is not addressable from B's
request. The integration suite asserts the same prompt from a second tenant is a
`MISS` and that the first tenant still gets its own `HIT-L1` afterwards.
Residual: none via the API as specified; risk concentrates in implementation
drift (a new read path bypassing namespace construction) and direct store
access.

### 4.2 API key compromise

Attack: key leaked from client code, logs, or a repo. Impact: attacker
impersonates the tenant, spends its token budget, reads its cache namespace
(including probing via I2), and can poison its cache within guardrail limits.
Mitigations: hashed storage (a DB leak does not yield keys), prefix-only
listing, one-time plaintext display, immediate revocation, per-key RPM/token
limits bounding spend rate, audit attribution by key id for detection.
Operator response: revoke (`DELETE /admin/keys/{id}`), issue a new key,
review `GET /admin/audit` for the key's activity, purge tenant cache if
poisoning is suspected. Residual: no automatic expiry, anomaly detection, or
IP allowlisting in Phase 1; detection depends on operators watching analytics.

### 4.3 PII leakage through cache

Attack/accident: a prompt containing an email, phone, SSN, card number, or
API key is cached; a later semantically similar prompt from another end user
of the same tenant receives an answer containing that PII. Mitigation:
write-side scan blocks the write (I1); the exchange is answered but never
stored, and the repeat-miss behavior is integration-verified. Residual: pattern
false negatives, PII in the provider response to a clean prompt (the scan
covers messages, and response-side scanning is not in the contract), and PII
sent to providers on misses. Tenants handling regulated data should bypass
cache for those flows and treat guardrails as a safety net, not a control of
record.

### 4.4 Prompt-injection caching and semantic false hits

Attack: injection payload ("ignore previous instructions...") aims to store
attacker-chosen output; or, without malice, two similar prompts needing
different answers collide semantically. Mitigations: injection signatures
block the write (E2/T2); default threshold 0.94 is conservative; similarity
is reported on every L2 hit so callers can audit match quality; bypass and
threshold headers give per-request control. Residual: signature evasion by
rephrasing, and inherent false-hit risk at any threshold below 1.0. The
product position (PRD non-goals) is that semantic hits are a cost/latency
optimization with a correctness trade-off the caller accepts or opts out of.

### 4.5 DDoS and quota exhaustion

Attack: flood requests to exhaust gateway concurrency, provider quota, or
cache storage. Mitigations: auth before work, per-key RPM + daily token
budget with 429/`Retry-After` (D1), hits counted toward RPM, bounded
provider timeouts and circuit breakers (D3), TTL + eviction bounding storage
(D2), chaos toggles and purge for operator response. Residual: volumetric
attacks and multi-key abuse need edge rate limiting/WAF and provider-side
quota alarms, which are deployment responsibilities outside Phase 1. The
mock-fallback hazard belongs here too: if `ALLOW_MOCK_FALLBACK` is left on
in production, an outage (or induced provider failure) silently serves mock
answers; the control is configuration discipline plus alerting on
`X-Provider-Used: mock` for real models.

## 5. Security requirements checklist for deployment

- Override `ADMIN_TOKEN` and `DEMO_API_KEY`; never run defaults outside a
  developer machine. Do not seed the demo tenant in production.
- Set `ALLOW_MOCK_FALLBACK=false` wherever real traffic is served.
- Terminate TLS in front of the gateway; bearer keys and the admin token are
  only as safe as the transport.
- Network-restrict `/admin/*` and the frontend console; keep Redis, Qdrant,
  and Postgres off public networks with their own credentials.
- Watch `provider_failovers_total`, `circuit_breaker_state`, 401/429 rates,
  and cost anomalies per key; revoke and rotate keys on suspicion.
- Purge a tenant's cache (`POST /admin/cache/purge {tenant_id}`) after key
  compromise, poisoning suspicion, or a tenant offboarding/data-deletion
  request. Note TTL expiry is not a deletion guarantee for compliance
  purposes; purge is the explicit mechanism, and backups of stores are the
  operator's responsibility.

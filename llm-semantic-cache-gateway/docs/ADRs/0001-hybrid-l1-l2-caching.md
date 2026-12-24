# ADR 0001: Hybrid L1 exact + L2 semantic caching

## Status

Accepted (Phase 1).

## Context

Repeated LLM prompts come in two forms:

1. Exact repeats: retries, identical classification requests, the same support
   question pasted verbatim. These are common and trivially identifiable by
   hashing the payload.
2. Near-duplicates: the same question rephrased ("What is the capital of
   France?" vs "What is the capital city of France?"). These need embeddings
   and vector similarity to detect.

A semantic-only cache pays embedding computation plus a vector search on every
request, including exact repeats, and puts the p95 latency target for the
cheapest, most common hit at risk (PRD target: L1 hit p95 < 15 ms, L2 hit
p95 < 60 ms). An exact-only cache is fast and safe but misses the paraphrase
traffic that motivates semantic caching in the first place.

Correctness constraints apply to both tiers: entries are namespaced by
`(tenant_id, model, temperature_bucket, system_prompt_hash)`, so an answer is
only ever replayed for the same tenant, model, temperature bucket, and system
prompt. A semantic hit additionally carries false-hit risk: two similar
prompts can need different answers. A false hit returns a wrong answer with
full confidence, which is worse than a miss.

## Decision

Use a two-tier cache, checked in order:

- **L1 (exact)**: Redis (or in-memory fallback) keyed by namespace plus
  SHA-256 of the whitespace-normalized, case-sensitive payload. Checked first,
  before any embedding is computed. An L1 hit never pays embedding cost.
- **L2 (semantic)**: Qdrant (or in-memory vector fallback) search over prompt
  embeddings, filtered by the full namespace, `limit: 1`, cosine similarity
  greater than or equal to a threshold. Default threshold is **0.94**;
  callers may override per request with `X-Cache-Threshold`.
- On a miss, the provider response is written to both tiers (subject to
  write-side guardrails, ADR 0003) with the same TTL (default 24 h,
  `X-Cache-TTL` override).
- `X-Cache-Bypass: true` skips both tiers for read and write.
- Response headers report the tier (`HIT-L1`, `HIT-L2`, `MISS`, `BYPASS`) and,
  for L2, the similarity score, so callers and operators can see which tier
  answered and how close the match was.

Normalization is whitespace-only and case-sensitive. Case folding was rejected:
case carries meaning in code, names, and acronyms, and conflating
`"US"`/`"us"`-style prompts buys little hit ratio at real correctness risk.

## Consequences

Positive:

- Exact repeats, expected to be the larger share of hits, are served with a
  single Redis GET and no embedding or vector search, keeping the 15 ms p95
  target achievable.
- Paraphrase traffic is still captured by L2, with a conservative default
  threshold that favors correctness over hit ratio.
- Either tier can fail independently: Redis down degrades to L2 + provider,
  Qdrant down degrades to L1 + provider. Neither failure takes the gateway
  down.
- Per-request threshold and bypass headers give callers an explicit escape
  hatch for workloads that cannot tolerate semantic matching.

Negative / costs:

- Two stores to operate, size, and keep consistent. Writes go to both;
  eviction and TTL expiry can leave an entry in one tier and not the other.
  This is acceptable because each tier is independently correct to serve
  from, but purge must clear both tiers (admin purge does).
- Storage cost is duplicated: payload in L1 plus vector and payload in L2.
  Capacity math is in PRD section 6.2; entry caps and eviction are required
  at scale.
- Semantic false hits remain possible at any threshold below 1.0. The 0.94
  default, namespace scoping, and similarity reporting mitigate but do not
  eliminate this. Workloads needing exactness must bypass or raise the
  threshold.
- Embedding model choice is a deployment constant: changing models changes
  vector dimension/space and requires a new L2 collection and a cold cache.

Alternatives considered:

- **Semantic-only**: simpler, one store, but every hit pays embedding +
  search latency and cost, including exact repeats.
- **Exact-only**: simplest and safest, but abandons paraphrase hit ratio,
  which is the product's reason to exist.
- **L2 first, L1 as backfill**: no benefit; L1 is strictly cheaper to check
  and strictly more certain when it hits.

# Runbook

Operational procedures for the LLM semantic cache gateway. All admin
calls need the `X-Admin-Token` header (env `ADMIN_TOKEN`; the
`dev-admin-token` default is local-only). Examples assume the backend
on `http://localhost:8000`:

```bash
export ADMIN='X-Admin-Token: dev-admin-token'   # replace outside local dev
```

Key signals: `GET /health/ready` (db/cache/vector checks plus
`audit_queue_depth`), `GET /metrics` (Prometheus:
`gateway_requests_total`, `cache_hits_total{layer}`,
`cache_latency_seconds{level}`, `provider_failovers_total`,
`cost_saved_usd_total`, `circuit_breaker_state{provider}`,
`audit_dropped_total`, `audit_queue_depth`), `GET /admin/analytics`,
`GET /admin/audit`, `GET /admin/cache/entries`,
`GET /admin/providers`. Structured JSON logs carry `request_id`,
`cache_status`, `provider`, and `prompt_version` per chat request.

Default L2 threshold is **0.94** (`CACHE_THRESHOLD`), chosen
conservative: a false hit serves a wrong answer, a false miss costs
one provider call. `python evals/cache_eval.py` measures precision /
recall / false-positive rate over 58 labeled pairs (paraphrases vs
adversarial near-misses) with the production embedding + guard; it
fails if FPR at the default threshold exceeds 2%.

---

## Incident 1: Cache poisoning / PII in cache — purge

**Detection**

- User report or audit review shows a wrong, attacker-chosen, or
  PII-bearing answer being replayed (`X-Cache-Status: HIT-L1|HIT-L2`
  on a prompt that should not match).
- `GET /admin/cache/entries?limit=100` shows suspicious previews
  (injection text, emails, card-like numbers, another tenant's data).
  Write-side guardrails should have blocked PII/injection writes, so
  an entry like this means a guardrail gap or direct store access.
- `cache_hits_total` spikes for one tenant while provider spend drops
  unexpectedly.

**Triage**

1. Identify scope: which tenant(s), model, and prompt version?
   `GET /admin/cache/entries` (tenant, model, preview, TTL) and
   `GET /admin/audit` (who was served hits, when). Entries record
   their `prompt_version` (default `v1` when the caller sent no
   `X-Prompt-Version` header).
2. Decide the narrowest purge that covers the bad entries:
   one tenant, one prompt version (all tenants), or everything.

**Mitigation**

```bash
# One tenant:
curl -X POST localhost:8000/admin/cache/purge -H "$ADMIN" \
  -H 'Content-Type: application/json' -d '{"tenant_id": "acme"}'
# -> {"purged": N}

# One prompt version across ALL tenants (bad prompt rollout / poisoned
# entries written under that version; callers should move to a new
# X-Prompt-Version value):
curl -X DELETE 'localhost:8000/admin/cache?prompt_version=v2' -H "$ADMIN"
# -> {"purged": N}

# Everything (last resort; expect a cold-cache provider-cost spike):
curl -X POST localhost:8000/admin/cache/purge -H "$ADMIN" \
  -H 'Content-Type: application/json' -d '{}'
```

Both purge paths clear L1 (Redis/memory) and L2 (Qdrant/memory).
If a single API key is compromised, also revoke it:
`DELETE /admin/keys/{id}` (takes effect on the next request, 401).

**Verification**

1. `GET /admin/cache/entries` no longer lists the bad entries.
2. Replay the offending prompt: response header must be
   `X-Cache-Status: MISS` (fresh provider answer), and a second
   identical request may then legitimately `HIT-L1` on the new entry.
3. For prompt-version purges, confirm other versions still hit
   (send a known prompt with its `X-Prompt-Version` and check
   `HIT-L1`), proving the blast radius was one version.
4. Watch `cache_hits_total` and `/admin/analytics` hit ratio recover.

---

## Incident 2: Provider outage + circuit-breaker triage

**Detection**

- `circuit_breaker_state{provider="openai"}` = 1 (open) in `/metrics`;
  `provider_failovers_total` climbing; `X-Provider-Used` shows
  unexpected failover (e.g. `mock` when `ALLOW_MOCK_FALLBACK=true`).
- 502s on uncached prompts, or latency p95 (`/admin/analytics`
  `latency_ms.uncached`) spiking. Cached prompts keep serving during
  an outage — that is expected, not a bug.

**Triage**

```bash
curl localhost:8000/admin/providers -H "$ADMIN"
# [{name, state: closed|open|half_open, failures, successes, chaos_enabled}]
```

- Breaker opens after 3 consecutive failures, half-opens after 10 s
  (one probe request decides). `failures`/`successes` are cumulative
  counters; `state` is the live signal.
- Check `chaos_enabled` first: if true, someone (or a test) forced
  the failure — this is not a provider outage.
- Check provider credentials/config (env `OPENAI_API_KEY`,
  `GEMINI_API_KEY`, `GROQ_API_KEY`, `GENERIC_PROVIDER_*`) and the
  provider's own status page before assuming a gateway bug.

**Mitigation**

```bash
# Turn chaos off if it was left on:
curl -X POST localhost:8000/admin/providers/openai/chaos -H "$ADMIN" \
  -H 'Content-Type: application/json' -d '{"enabled": false}'

# Reset a breaker after the provider recovers (or to force a probe):
curl -X POST localhost:8000/admin/providers/openai/reset -H "$ADMIN"
# -> {"name": "openai", "state": "closed"}
```

- Failover is automatic along the model-prefix chain (primary, then
  `mock` last only if `ALLOW_MOCK_FALLBACK=true`). In production set
  `ALLOW_MOCK_FALLBACK=false` so an outage surfaces as 502 instead of
  silently serving mock answers.
- If one provider is down for a long window, steer callers to a model
  served by a healthy provider; do not purge the cache — hits are
  your outage shield.

**Verification**

1. `GET /admin/providers`: target provider `state: closed`,
   `successes` incrementing on new uncached requests.
2. Send a bypass request (`X-Cache-Bypass: true`) for the affected
   model; expect 200 with `X-Provider-Used` = the real provider.
3. `provider_failovers_total` stops climbing; 502 rate returns to 0.

---

## Incident 3: L2 embedding latency spike

**Detection**

- `cache_latency_seconds{level="l2"}` p95 rising (vs `level="l1"`,
  which should stay flat — L1 is a hash lookup, L2 pays embedding +
  vector search).
- `/health/ready` `checks.embedding` shows the mode:
  `fastembed:BAAI/bge-small-en-v1.5` (real model, CPU-bound) or
  `hashed-ngram-384` (fallback, near-instant). A spike right after a
  deploy usually means the mode flipped (fastembed became importable)
  or the model is contending for CPU.
- Overall chat latency up while provider latency and hit ratio are
  unchanged; `audit_queue_depth` climbing means the DB writer is
  behind, a different problem (see below).

**Triage**

1. Confirm it is L2: compare `cache_latency_seconds` histograms by
   `level`; check `checks.vector_backend` (`qdrant` vs `memory`) and
   Qdrant health if remote.
2. Check host CPU: fastembed inference runs in a worker thread per
   request; saturation shows as queueing on every miss *and* every
   L2 lookup.
3. Rule out the audit path: `audit_queue_depth` in `/health/ready`
   and `audit_dropped_total` in `/metrics`. The chat path only
   enqueues audit rows (bounded queue, `AUDIT_QUEUE_SIZE`, default
   1000; overflow drops the newest row, increments
   `audit_dropped_total`, and logs `audit_row_dropped_queue_full`),
   so DB slowness must not add request latency — if depth grows,
   fix Postgres, not the gateway hot path.

**Mitigation** (pick by severity)

- **Raise the threshold / bypass L2 for sensitive callers**:
  per-request `X-Cache-Threshold: 0.97` reduces false hits but does
  not skip the embedding; `X-Cache-Bypass: true` skips cache read
  and write entirely (provider latency only). Use bypass for
  latency-critical tenants during the incident.
- **Fall back to hashed embeddings**: uninstall/rename the
  `fastembed` package (or deploy the image without the `embeddings`
  extra) and restart. The gateway logs `embedding=hashed-ngram-384`
  at startup and in `/health/ready`. Trade-off, measured by
  `evals/cache_eval.py`: recall at the 0.94 default is lower with
  hashed vectors (more misses, more provider spend), precision/FPR
  stay guarded. Existing Qdrant vectors were embedded by the old
  model — purge the cache (`POST /admin/cache/purge {}`) when
  switching embedding modes, or old and new vectors will be compared
  as if they shared a space.
- **Scale the real fix**: more CPU / replicas for embedding, or move
  Qdrant closer (same network) if vector search dominates.

**Verification**

1. `cache_latency_seconds{level="l2"}` p95 back to baseline;
   `/health/ready` shows the expected embedding mode and
   `audit_queue_depth` near 0.
2. Semantic hit still works: send a prompt, then a paraphrase with
   `X-Cache-Threshold: 0.80`; expect `HIT-L2` on the second. Send an
   adversarial near-miss (e.g. "enable X" after caching "disable X"
   wording) and expect `MISS` — the number/entity/intent guard must
   still block it.
3. `python evals/cache_eval.py` passes (FPR ≤ 2% at default 0.94) in
   the embedding mode you are now running.

# LLM Semantic Cache & Multi-Provider AI Gateway

OpenAI-compatible gateway with a two-layer cache (L1 exact + L2 semantic),
multi-provider failover with circuit breakers, per-key RPM/TPM/USD-budget
limits, write-side PII/prompt-injection guardrails, and a Next.js operator
console. Runs locally at $0 with a mock provider; real adapters for OpenAI,
Gemini, Groq, and any OpenAI-compatible endpoint activate when API keys are set.

## Architecture

```mermaid
flowchart LR
  Client -->|POST /v1/chat/completions| GW[FastAPI gateway]
  GW --> Auth[Hashed API keys + Lua RPM/TPM/USD limiter]
  Auth --> L1[(Redis L1 exact SHA-256)]
  L1 -->|miss| L2[(Qdrant L2 semantic cosine)]
  L2 -->|miss| Prov[Provider chain + circuit breakers]
  Prov --> Mock[Mock $0] & OpenAI & Gemini & Groq
  GW --> Q[Bounded async audit queue] --> PG[(Postgres usage/audit)]
  GW --> Prom[Prometheus /metrics] --> Graf[Grafana]
  Console[Next.js console :3000] --> GW
```

Namespace for both cache layers: `(tenant_id, model, temperature_bucket,
system_prompt_hash, prompt_version)`. Without `REDIS_URL` / `QDRANT_URL` /
`DATABASE_URL`, embedded equivalents run behind the same interfaces
(in-memory L1/vector, in-process atomic limiter, SQLite) so the full stack
and test suite run natively with no Docker. With the URLs set, the real
Redis (atomic Lua), Qdrant, and Postgres (Alembic) paths are used.
Embeddings: `fastembed` BAAI/bge-small-en-v1.5 when installed
(`pip install -e backend[embeddings]`), otherwise a deterministic local
hashed n-gram embedding (mode reported by `GET /health/ready`).
L2 hits additionally pass a numeric/entity mismatch guard, so
"capital of France" never serves "capital of Germany".

## Quickstart

Native (no Docker), one command:

```bash
./scripts/run_local.sh
# Backend  http://localhost:8000/docs   demo key: sk-demo-local-key-0001 (120 RPM)
# Frontend http://localhost:3000        admin token: dev-admin-token
```

Docker Compose (backend, frontend, Postgres, Redis, Qdrant, Prometheus,
Grafana on :3001):

```bash
docker compose up --build
```

> Verified status: this repository was built and verified natively
> (embedded mode) in a VM without Docker. Compose/CI files are
> YAML-validated and statically audited; the Docker stack itself was not
> container-run here. CI runs the backend suite against real
> Postgres/Redis/Qdrant service containers.

## API examples

```bash
curl -i http://localhost:8000/v1/chat/completions \
  -H "Authorization: Bearer sk-demo-local-key-0001" \
  -H "Content-Type: application/json" \
  -d '{"model":"mock-llm","messages":[{"role":"user","content":"What is the capital of France?"}]}'
# repeat -> X-Cache-Status: HIT-L1 ; paraphrase with -H "X-Cache-Threshold: 0.80" -> HIT-L2
# headers: X-Cache-Status, X-Cache-Similarity, X-Provider-Used, X-Latency-Ms, X-Cost-Saved-USD
# controls: X-Cache-Bypass, X-Cache-TTL, X-Cache-Threshold, X-Prompt-Version
# streaming: "stream": true -> OpenAI SSE chunks + [DONE], replayed identically on hits

curl -X DELETE "http://localhost:8000/admin/cache?prompt_version=v1" \
  -H "X-Admin-Token: dev-admin-token"   # invalidate one prompt version everywhere
```

Admin API (`X-Admin-Token` required): `/admin/analytics`, `/admin/keys`
(create/revoke, RPM/TPM/USD limits), `/admin/providers` (+ chaos toggle,
breaker reset), `/admin/cache/entries`, `/admin/cache/purge`,
`DELETE /admin/cache?prompt_version=`, `/admin/audit`.

## Measured results (local, embedded mode, mock provider, this VM)

Load test: `loadtests/benchmark.py`, 600 requests, concurrency 10,
30% exact repeats / 30% paraphrases (threshold 0.80) / 40% unique
(k6 equivalent: `loadtests/benchmark.js`). Raw output:
`docs/benchmark_results.json`.

| Metric | Measured |
|---|---|
| Throughput | 85.3 RPS (600 req, 7.03 s wall) |
| Error rate | 0.0% |
| Hit ratio | 59.3% (296 L1, 60 L2, 244 miss) |
| L1 latency p50/p95/p99 | 53.2 / 109.2 / 129.7 ms (under load, shared 1.5-CPU VM) |
| L2 latency p50/p95/p99 | 53.9 / 87.0 / 141.3 ms (under load) |
| Miss latency p50/p95/p99 | 193.1 / 254.4 / 278.9 ms (includes 120 ms mock latency) |
| Sequential L1 / L2 p50 | 6.0 ms / 6.6 ms (`docs/sequential_latency.json`, similarity 0.8188) |
| Cost saved (mock price table) | $0.001311 over the run |

SLO targets (not measurements): L1 hit p95 < 15 ms, L2 hit p95 < 60 ms,
99.9% gateway availability. Sequential measurements meet the latency
targets; under-load numbers above reflect single-worker queueing on a
small shared VM, not a production sizing claim.

Cache-quality eval (`python evals/cache_eval.py`, 58 labeled pairs:
29 paraphrases, 29 adversarial near-misses; gate: FPR ≤ 2% at default
threshold, wired into CI):

| Threshold | Precision | Recall | FPR |
|---|---|---|---|
| 0.90 | 1.000 | 0.621 | 0.000 |
| 0.93 | 1.000 | 0.586 | 0.000 |
| **0.94 (default)** | **1.000** | **0.552** | **0.000** |
| 0.95 | 1.000 | 0.552 | 0.000 |
| 0.97 | 1.000 | 0.552 | 0.000 |

Default stays 0.94: a false hit is a wrong answer; a false miss is one
provider call. Recall is limited by the fallback embedding; fastembed
mode is expected to raise it (not measured here).

## Tests & quality gates

```bash
cd backend && .venv/bin/pytest tests/unit tests/integration   # 172 passed, 95% coverage
.venv/bin/ruff check app tests && .venv/bin/mypy --strict app && .venv/bin/bandit -r app
python evals/cache_eval.py
cd frontend && npx tsc --noEmit && npm run lint && npm run build
npm run test:e2e   # Playwright; needs stack running + browser installed
```

Playwright specs (`frontend/e2e/`) assert real backend state (key creation
visible via API, MISS → L1 → L2 badges, chaos toggle, metrics movement)
and run in CI. Locally the Chromium download failed in this VM, so E2E was
verified by build + live curl QA instead; no screenshots are claimed.

Mutation checks (post-build audit): inverting the L2 similarity check,
disabling the rate limiter, and disabling the PII guardrail each made the
suite fail (5 / 3 / 34 failures); all reverted, suite green again.

## Docs

- `docs/PRD.md`, `docs/DESIGN_DOC.md`, `docs/ADRs/`, `docs/THREAT_MODEL.md`
- `docs/RUNBOOK.md` — cache poisoning/PII purge, provider outage, L2 latency spike
- `STATUS.md` — phase-by-phase evidence and honest limitations
- CI: `.github/workflows/ci.yml` (lint/types/bandit, tests vs real
  Postgres/Redis/Qdrant services, cache eval gate, frontend build +
  Playwright, Docker build + Trivy); `cd.yml` tag-based GHCR release.

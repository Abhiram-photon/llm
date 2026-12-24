# LLM Semantic Cache & Multi-Provider AI Gateway

LLM providers charge per call, and identical or near-identical prompts are
sent repeatedly in production traffic. This gateway sits in front of the
providers with an OpenAI-compatible API and answers from cache when it can:

- **L1 exact cache** — SHA-256 of the normalized request; a repeat prompt
  never reaches the provider.
- **L2 semantic cache** — embedding similarity search (Qdrant), guarded by a
  numeric/entity mismatch check so "capital of France" cannot serve
  "capital of Germany".
- **Provider failover** — OpenAI, Gemini, Groq, any OpenAI-compatible
  endpoint, and a $0 mock; per-provider circuit breakers with manual reset
  and a chaos toggle for demos.
- **Per-key limits** — RPM, TPM, and daily USD budget enforced atomically
  (Redis Lua in real mode, an equivalent locked in-process limiter locally).
- **Guardrails** — PII redaction and prompt-injection screening on the write
  path; prompt-version namespacing so a system-prompt change invalidates
  stale answers.
- **Operator console** — Next.js dashboard: live analytics, playground,
  API key management, cache explorer with purge.

Runs locally at $0 with the mock provider. Real backends (Postgres, Redis,
Qdrant) activate when their URLs are set; without them, embedded equivalents
(in-memory L1/vector, SQLite, hashed n-gram embeddings) run behind the same
interfaces, so the full stack and test suite work natively with no Docker.

## Architecture

```mermaid
flowchart LR
  Client -->|POST /v1/chat/completions| GW[FastAPI gateway]
  GW --> Auth[Hashed API keys + RPM/TPM/USD limiter]
  Auth --> L1[(L1 exact SHA-256)]
  L1 -->|miss| L2[(L2 semantic cosine)]
  L2 -->|miss| Prov[Provider chain + circuit breakers]
  Prov --> Mock[Mock $0] & OpenAI & Gemini & Groq
  GW --> Q[Bounded async audit queue] --> PG[(Usage/audit store)]
  GW --> Prom[Prometheus /metrics] --> Graf[Grafana]
  Console[Next.js console :3000] --> GW
```

Cache namespace for both layers:
`(tenant_id, model, temperature_bucket, system_prompt_hash, prompt_version)`.
Embeddings: `fastembed` BAAI/bge-small-en-v1.5 when installed
(`pip install -e backend[embeddings]`), otherwise a deterministic local
hashed n-gram embedding (the active mode is reported by `GET /health/ready`).

## Screenshots

Captured 2026-12-24 against a local embedded-mode stack (mock provider):

| Overview | Playground (L2 hit) |
|---|---|
| ![Overview](docs/screenshots/overview.png) | ![Playground](docs/screenshots/playground-l2-hit.png) |

| API keys | Cache explorer |
|---|---|
| ![API keys](docs/screenshots/keys.png) | ![Cache explorer](docs/screenshots/explorer.png) |

![Overview, mobile](docs/screenshots/overview-mobile.png)

Regenerate with `make screenshots` (Playwright; requires the stack running
on :8000/:3000 — start it with `./scripts/run_local.sh` first).

## Local setup (3 commands, no Docker)

```bash
python3 -m venv backend/.venv && backend/.venv/bin/pip install -r backend/requirements.txt
cd frontend && npm ci
./scripts/run_local.sh
```

Backend on http://localhost:8000/docs, frontend on http://localhost:3000.
Demo credentials (local-only defaults, override via env):
key `sk-demo-local-key-0001`, admin token `dev-admin-token`.

With Docker (backend, frontend, Postgres, Redis, Qdrant, Prometheus,
Grafana on :3001), one command: `docker compose up --build`.
Configuration is via `.env` — copy `.env.example` (root) or
`backend/.env.example` (backend only) and fill in provider keys.

> Status: verified natively in embedded mode. The Docker stack was not
> container-run in the dev VM (no Docker there); Compose/CI files are
> YAML-validated and statically audited, and CI runs the backend suite
> against real Postgres/Redis/Qdrant service containers.

## API examples

```bash
curl -i http://localhost:8000/v1/chat/completions \
  -H "Authorization: Bearer sk-demo-local-key-0001" \
  -H "Content-Type: application/json" \
  -d '{"model":"mock-llm","messages":[{"role":"user","content":"What is the capital of France?"}]}'
# repeat the same call -> X-Cache-Status: HIT-L1
# paraphrase with -H "X-Cache-Threshold: 0.80" -> HIT-L2
# response headers: X-Cache-Status, X-Cache-Similarity, X-Provider-Used,
#                   X-Latency-Ms, X-Cost-Saved-USD
# request controls: X-Cache-Bypass, X-Cache-TTL, X-Cache-Threshold,
#                   X-Prompt-Version
# streaming: "stream": true -> OpenAI SSE chunks + [DONE], replayed on hits

curl -X DELETE "http://localhost:8000/admin/cache?prompt_version=v1" \
  -H "X-Admin-Token: dev-admin-token"   # invalidate one prompt version everywhere
```

Admin API (`X-Admin-Token` required): `/admin/analytics`, `/admin/keys`
(create/revoke, RPM/TPM/USD limits), `/admin/providers` (chaos toggle,
breaker reset), `/admin/cache/entries`, `/admin/cache/purge`,
`DELETE /admin/cache?prompt_version=`, `/admin/audit`.

## Measured results

Environment for all numbers below: shared VM, 2 vCPU (Intel Xeon 2.6 GHz),
4 GB RAM; Python 3.11.2 (Docker/CI use 3.12); embedded mode (SQLite +
in-memory caches + hashed n-gram embeddings); mock provider with 120 ms
simulated latency, $0 cost. Re-measured 2026-12-24 after the audit fixes.

Load test: `loadtests/benchmark.py`, 600 requests, concurrency 20,
30% exact repeats / 30% paraphrases (threshold 0.80) / 40% unique
(k6 equivalent: `loadtests/benchmark.js`). Raw output:
`docs/benchmark_results.json`.

| Metric | Measured |
|---|---|
| Throughput | 98.2 RPS (600 req, 6.11 s wall) |
| Error rate | 0.0% |
| Hit ratio | 58.7% (292 L1, 60 L2, 248 miss) |
| L1 latency p50/p95/p99 | 127.8 / 229.1 / 297.9 ms (under load) |
| L2 latency p50/p95/p99 | 141.0 / 279.5 / 307.2 ms (under load) |
| Miss latency p50/p95/p99 | 268.6 / 401.9 / 495.4 ms (includes 120 ms mock latency) |
| Sequential L1 / L2 p50 | 5.2 ms / 6.7 ms (n=5 each, `docs/sequential_latency.json`) |
| Cost saved (mock price table) | $0.001296 over the run |

Under-load latencies reflect single-worker queueing on a small shared VM,
not a production sizing claim. SLO targets (not measurements): L1 hit
p95 < 15 ms, L2 hit p95 < 60 ms, 99.9% gateway availability.

Cache-quality eval (`python evals/cache_eval.py`, 58 labeled pairs:
29 paraphrases, 29 adversarial near-misses; the guard blocks all 29
near-misses outright; gate: FPR ≤ 2% at the default threshold, wired
into CI):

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

Current state (same environment as above): **217 passed, 3 skipped**
(the skips are the real-Postgres/Redis/Qdrant suite, which runs in CI
against service containers), 94% line coverage, ruff / mypy --strict /
bandit clean, frontend lint + types + production build clean.

```bash
cd backend && .venv/bin/pytest tests                        # 217 passed, 3 skipped
cd .. && backend/.venv/bin/ruff check --config backend/pyproject.toml backend evals loadtests
backend/.venv/bin/mypy --strict --config-file backend/pyproject.toml backend/app
backend/.venv/bin/bandit -r backend/app -ll
python evals/cache_eval.py                                   # FPR gate at 0.94
cd frontend && npm run lint && npx tsc --noEmit && npm run build
npm run test:e2e                                           # Playwright; CI-run
```

Playwright specs (`frontend/e2e/`) assert real backend state (key creation
visible via API, MISS → L1 → L2 badges, explorer purge, chaos toggle,
metrics movement). In the dev VM the Playwright browser download is
blocked by the sandbox network, so E2E runs in CI; locally the same flows
were driven in headless Chromium against the live stack (MISS → HIT-L1 →
HIT-L2 in the playground, zero console errors) — see the screenshots above.

## Docs

- `docs/PRD.md`, `docs/DESIGN_DOC.md`, `docs/ADRs/`, `docs/THREAT_MODEL.md`
- `docs/RUNBOOK.md` — cache poisoning/PII purge, provider outage, L2 latency spike
- `STATUS.md` — phase-by-phase evidence and honest limitations
- CI: `.github/workflows/ci.yml` (lint/types/bandit, tests vs real
  Postgres/Redis/Qdrant services, cache-eval gate, frontend build +
  Playwright, Docker build + Trivy); `cd.yml` tag-based GHCR release.

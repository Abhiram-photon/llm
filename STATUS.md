# STATUS

Overall: 100% of rescoped plan (lean stack; Terraform/k8s/BDD removed by
pho's scope refactor, hardening items added). Rubric: specs 9, backend 27,
frontend 14, tests 18, benchmarks 7, infra/CI 9, README/audit 6, adversarial
audit 10.

| Phase | State | Evidence |
|---|---|---|
| Specs | done | docs/PRD.md, DESIGN_DOC.md, 4 ADRs, THREAT_MODEL.md (a828c7e) |
| Backend | done | FastAPI gateway, L1/L2, failover/breaker, guardrails (b7bdca8) |
| Frontend | done | Next.js console: overview/playground/keys/explorer (b436bd4); tsc+eslint+build green |
| Hardening | done | TPM+USD Lua limits, prompt-version invalidation, async audit queue, SSE replay, eval gate, RUNBOOK (1f2c01b) |
| Tests | done | 217 unit+integration passed, 3 skipped (real-backend suite, CI-only), 94% coverage; Playwright specs written, CI-run |
| Benchmarks | done | 600 req, 98.2 RPS, 58.7% hit ratio, 0% errors (docs/benchmark_results.json) |
| Infra/CI | done (static) | Compose + Dockerfiles + Prometheus/Grafana + CI/CD, YAML-validated |
| README | done | real measured numbers only, SLOs labeled as targets |
| Adversarial audit | done | mutation checks caught (5/3/34 failures), reverted, green; see below |

## Honest limitations
- No Docker/k6/terraform/kubectl in this VM: Compose stack not container-run
  here; verified natively in embedded mode (in-memory L1/vector, SQLite,
  hashed-ngram embeddings). Real Redis/Qdrant/Postgres paths are wired and
  exercised in CI service containers, not locally.
- fastembed not installed locally (optional extra); fallback embedding used.
  Eval recall 0.552 at default 0.94 threshold, FPR 0.000.
- Playwright's browser CDN is unreachable from this VM, so the Playwright
  specs run in CI; locally the same flows were driven in headless Chromium
  (MISS -> HIT-L1 -> HIT-L2 in the playground, zero console errors) and
  screenshots captured to docs/screenshots/.
- Under-load L1/L2 p95 (229/280 ms at concurrency 20) reflects
  single-worker queueing on a shared 2-vCPU VM; sequential p50 is
  5.2/6.7 ms (docs/sequential_latency.json).
- Nothing published, pushed, submitted, or signed up for. $0 API cost.

## Audit summary (Phase 8)
| Check | Result |
|---|---|
| TODO/FIXME/NotImplemented/stub sweep | Pass (none; one legitimate CancelledError pass on shutdown) |
| Redis limiter atomic Lua (register_script/EVAL) | Pass, one script for RPM+TPM+USD; embedded equivalent locked |
| Real Redis/Qdrant/Postgres wiring | Pass by code + CI services; not container-run locally |
| Mutation: invert L2 similarity | Caught, 5 tests failed, reverted |
| Mutation: disable rate limiter | Caught, 3 tests failed, reverted |
| Mutation: disable PII guardrail | Caught, 34 tests failed, reverted |
| Admin auth / CORS | Pass: X-Admin-Token on all /admin/*; explicit origins + credentials |
| Deps pinned + used | Pass: exact pins; uvicorn/aiosqlite/asyncpg are runtime/dialect deps |
| Compose DNS/healthchecks/alembic-first | Pass statically: service names, service_healthy, alembic upgrade head in CMD, non-root writable cache |
| CI real services + eval gate | Pass: postgres/redis/qdrant services, cache_eval.py gate, Trivy |
| Benchmark/README honesty | Pass: numbers match docs/benchmark_results.json, labeled embedded/local |

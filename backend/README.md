# Backend — LLM Semantic Cache Gateway

FastAPI (async) gateway: L1 exact cache, L2 semantic cache, per-key rate
limiting + daily token budget, provider failover with circuit breakers,
guardrails (PII / prompt injection => no cache write), Prometheus metrics,
structlog JSON logs, OpenTelemetry tracing (console exporter opt-in).

## Run natively (no Docker required)

```bash
cd backend
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/uvicorn app.main:app --port 8000
```

With no `REDIS_URL` / `QDRANT_URL` / `DATABASE_URL` set, embedded fallbacks
are used behind the same interfaces: in-memory L1 (TTL), in-memory cosine
vector store, in-process atomic sliding-window rate limiter, SQLite
(`gateway.db`, WAL) via aiosqlite. Set the URLs to use Redis (L1 + Lua
rate limiter), Qdrant (L2), and Postgres (asyncpg) instead.

Demo seed on first startup: tenant `demo`, API key from `DEMO_API_KEY`
(default `sk-demo-local-key-0001`, local only). Admin token from
`ADMIN_TOKEN` (default `dev-admin-token`).

```bash
curl -H "Authorization: Bearer sk-demo-local-key-0001" \
  -H "Content-Type: application/json" \
  -d '{"model":"mock-llm","messages":[{"role":"user","content":"hello"}]}' \
  http://localhost:8000/v1/chat/completions -i
```

## Embeddings

If `fastembed` is installed (`pip install ".[embeddings]"`), embeddings use
`BAAI/bge-small-en-v1.5`. Otherwise a deterministic local fallback is used:
signed multi-projection hashed token unigram+bigram TF vector (dim 384,
stopword removal + light stemming, L2-normalized). `/health/ready` reports
the active mode in `checks.embedding`.

## Env

`DATABASE_URL`, `REDIS_URL`, `QDRANT_URL`, `QDRANT_COLLECTION`,
`ADMIN_TOKEN`, `DEMO_API_KEY`, `MOCK_LATENCY_MS` (default 120),
`ALLOW_MOCK_FALLBACK` (default true), `CACHE_TTL_SECONDS`,
`CACHE_THRESHOLD` (default 0.94), `OPENAI_API_KEY`, `GEMINI_API_KEY`
(or `GOOGLE_API_KEY`), `GROQ_API_KEY`, `GENERIC_PROVIDER_BASE_URL`,
`GENERIC_PROVIDER_API_KEY`, `OTEL_CONSOLE_EXPORTER`.

## Migrations

```bash
.venv/bin/alembic upgrade head   # uses DATABASE_URL or sqlite default
```

## Checks

```bash
.venv/bin/ruff check app/
.venv/bin/mypy app/
.venv/bin/bandit -r app/ -q
```

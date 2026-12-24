# Infrastructure

Lean stack: one Docker Compose file at the repository root
(`docker-compose.yml`) runs the whole system — backend, frontend,
Postgres, Redis, Qdrant, Prometheus, and Grafana:

```bash
docker compose up --build
```

- Frontend console: http://localhost:3000
- Backend API: http://localhost:8000 (`GET /health/live`, `/metrics`)
- Prometheus: http://localhost:9090, Grafana: http://localhost:3001

For a zero-dependency local run, start the backend alone
(`make dev-backend`): it falls back to embedded stores (sqlite,
in-memory L1/L2, in-process rate limiter) when `DATABASE_URL`,
`REDIS_URL`, and `QDRANT_URL` are unset, with identical API behavior.
Point those three env vars at managed Postgres/Redis/Qdrant to run
the same image against external services; no other deployment
machinery is required or shipped.

Images are built from `backend/Dockerfile` and `frontend/Dockerfile`
(build context: repository root), scanned in CI, and published to GHCR
by `.github/workflows/cd.yml` on `v*` tags. Observability (Prometheus
scrape config and the provisioned Grafana dashboard) lives in
`observability/` and is wired into the compose stack.

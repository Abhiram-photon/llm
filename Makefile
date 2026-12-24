# LLM semantic cache gateway — developer entry points.
#
# Native dev (no Docker):  make install && make dev-backend   (terminal 1)
#                          make dev-frontend                  (terminal 2)
# Full stack in Docker:    make docker-up

PYTHON ?= python3
PIP ?= $(PYTHON) -m pip
NPM ?= npm
COMPOSE ?= docker compose
BASE_URL ?= http://localhost:8000

.PHONY: help install dev-backend dev-frontend test lint eval bench \
        docker-up docker-down screenshots

help:
	@echo "Targets:"
	@echo "  install       Install backend (pip) and frontend (npm ci) dependencies"
	@echo "  dev-backend   Run the FastAPI gateway on :8000 with reload"
	@echo "  dev-frontend  Run the Next.js console on :3000"
	@echo "  test          Run backend tests (unit + integration)"
	@echo "  eval          Run the L2 semantic-cache eval (evals/cache_eval.py)"
	@echo "  lint          Ruff + mypy + bandit (backend), ESLint + tsc (frontend)"
	@echo "  bench         Run the k6 mixed-traffic benchmark (loadtests/benchmark.js)"
	@echo "  docker-up     Build and start the full compose stack"
	@echo "  docker-down   Stop the compose stack (volumes are kept)"
	@echo "  screenshots   How UI screenshots are captured for review"

install:
	$(PIP) install -r backend/requirements.txt
	@if [ -f frontend/package-lock.json ]; then \
		$(NPM) --prefix frontend ci; \
	else \
		$(NPM) --prefix frontend install; \
	fi

dev-backend:
	cd backend && $(PYTHON) -m uvicorn app.main:app --host 0.0.0.0 --port 8000 --reload

dev-frontend:
	$(NPM) --prefix frontend run dev -- --port 3000

test:
	$(PYTHON) -m pytest backend/tests -q

eval:
	$(PYTHON) evals/cache_eval.py

lint:
	$(PYTHON) -m ruff check --config backend/pyproject.toml backend evals loadtests
	$(PYTHON) -m mypy --strict --config-file backend/pyproject.toml backend/app
	$(PYTHON) -m bandit -r backend/app -ll -q
	$(NPM) --prefix frontend run lint
	cd frontend && npx tsc --noEmit

bench:
	@if command -v k6 >/dev/null 2>&1; then \
		BASE_URL=$(BASE_URL) k6 run loadtests/benchmark.js; \
	else \
		echo "k6 is not installed in this environment." >&2; \
		echo "Install k6 (https://grafana.com/docs/k6/latest/set-up/install-k6/)" >&2; \
		echo "then re-run 'make bench', or run the Python harness:" >&2; \
		echo "  $(PYTHON) loadtests/benchmark.py" >&2; \
		exit 1; \
	fi

docker-up:
	$(COMPOSE) up --build -d
	@echo "Frontend:   http://localhost:3000"
	@echo "Backend:    http://localhost:8000/health/live"
	@echo "Prometheus: http://localhost:9090"
	@echo "Grafana:    http://localhost:3001 (admin/admin unless overridden)"

docker-down:
	$(COMPOSE) down

screenshots:
	@echo "Screenshots are captured during browser QA, not by this Makefile:"
	@echo "  1. Start the stack:   make docker-up   (or dev-backend + dev-frontend)"
	@echo "  2. Open http://localhost:3000 and exercise /, /playground, /keys,"
	@echo "     and /explorer in a real browser (dark mode is the default theme)."
	@echo "  3. Save captures under docs/screenshots/ with descriptive names,"
	@echo "     e.g. docs/screenshots/overview.png, playground-cache-hit.png."
	@echo "Grafana panels (http://localhost:3001) can be exported per-panel"
	@echo "from the provisioned 'LLM Semantic Cache Gateway' dashboard."

# syntax=docker/dockerfile:1
# Build context is the repository root:
#   docker build -f backend/Dockerfile -t llm-semantic-cache-gateway-backend .

# ---------------------------------------------------------------------------
# Builder: install dependencies into an isolated virtualenv.
# ---------------------------------------------------------------------------
FROM python:3.12-slim AS builder

ENV PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PYTHONDONTWRITEBYTECODE=1

WORKDIR /build

RUN python -m venv /opt/venv
ENV PATH="/opt/venv/bin:${PATH}"

COPY backend/requirements.txt ./requirements.txt
RUN pip install --upgrade pip \
    && pip install -r requirements.txt \
    # pip vendors setuptools 70.3.0 (CVE-2025-47273, HIGH); the runtime
    # venv needs no installer, so drop pip/setuptools/wheel entirely.
    && pip uninstall -y pip setuptools wheel || true

# ---------------------------------------------------------------------------
# Runtime: slim image, non-root user, only the app and migrations.
# ---------------------------------------------------------------------------
FROM python:3.12-slim AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/opt/venv/bin:${PATH}" \
    PORT=8000

RUN groupadd --system --gid 10001 appgroup \
    && useradd --system --uid 10001 --gid appgroup --home-dir /app appuser

WORKDIR /app

COPY --from=builder /opt/venv /opt/venv
COPY --chown=appuser:appgroup backend/app ./app
COPY --chown=appuser:appgroup backend/alembic ./alembic
COPY --chown=appuser:appgroup backend/alembic.ini ./alembic.ini
# Writable home/cache for the non-root user (fastembed model cache lives here).
RUN mkdir -p /app/.cache && chown appuser:appgroup /app/.cache
ENV HOME=/app FASTEMBED_CACHE_PATH=/app/.cache/fastembed

USER appuser

EXPOSE 8000

# python:3.12-slim ships neither curl nor wget; probe with the stdlib.
HEALTHCHECK --interval=15s --timeout=5s --start-period=20s --retries=3 \
    CMD ["python", "-c", "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/health/live', timeout=4).status == 200 else 1)"]

# Migrations run before traffic is accepted; create_all in app startup is a
# no-op safety net for the embedded SQLite mode only.
CMD ["sh", "-c", "alembic upgrade head && exec uvicorn app.main:app --host 0.0.0.0 --port 8000"]

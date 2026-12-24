# syntax=docker/dockerfile:1
# Build context is the repository root:
#   docker build -f frontend/Dockerfile -t llm-semantic-cache-gateway-frontend .
#
# NEXT_PUBLIC_* values are inlined into the client bundle at build time by
# Next.js, so they must be passed as build args (not runtime env) and the
# image must be rebuilt when the public API URL changes.

# ---------------------------------------------------------------------------
# Dependencies
# ---------------------------------------------------------------------------
FROM node:24-alpine AS deps
WORKDIR /app
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci

# ---------------------------------------------------------------------------
# Builder
# ---------------------------------------------------------------------------
FROM node:24-alpine AS builder
WORKDIR /app

ARG NEXT_PUBLIC_API_URL=http://localhost:8000
ARG NEXT_PUBLIC_ADMIN_TOKEN=dev-admin-token
ARG NEXT_PUBLIC_DEMO_KEY=sk-demo-local-key-0001
ENV NEXT_PUBLIC_API_URL=${NEXT_PUBLIC_API_URL} \
    NEXT_PUBLIC_ADMIN_TOKEN=${NEXT_PUBLIC_ADMIN_TOKEN} \
    NEXT_PUBLIC_DEMO_KEY=${NEXT_PUBLIC_DEMO_KEY} \
    NEXT_TELEMETRY_DISABLED=1

COPY --from=deps /app/node_modules ./node_modules
COPY frontend/ ./
RUN npm run build

# ---------------------------------------------------------------------------
# Runtime: Next.js standalone output only (server + traced prod deps),
# non-root, production server on port 3000. The standalone tree is ~79MB
# versus copying the full build-stage node_modules (~600MB with dev deps).
# ---------------------------------------------------------------------------
FROM node:24-alpine AS runtime

ENV NODE_ENV=production \
    NEXT_TELEMETRY_DISABLED=1 \
    PORT=3000 \
    HOSTNAME=0.0.0.0

# busybox in node:24-alpine lags Alpine security fixes (CVE-2026-124747);
# upgrade OS packages, and drop npm/npx/corepack (npm bundles a vulnerable
# tar; the runtime only needs node + the standalone server).
RUN apk upgrade --no-cache \
    && rm -rf /usr/local/lib/node_modules/npm /usr/local/lib/node_modules/corepack \
        /usr/local/bin/npm /usr/local/bin/npx /usr/local/bin/corepack
RUN addgroup -S -g 10001 appgroup \
    && adduser -S -u 10001 -G appgroup -h /app appuser

WORKDIR /app
COPY --from=builder --chown=appuser:appgroup /app/.next/standalone ./
COPY --from=builder --chown=appuser:appgroup /app/.next/static ./.next/static

USER appuser

EXPOSE 3000

HEALTHCHECK --interval=15s --timeout=5s --start-period=20s --retries=3 \
    CMD wget -q -O /dev/null http://127.0.0.1:3000/ || exit 1

CMD ["node", "server.js"]

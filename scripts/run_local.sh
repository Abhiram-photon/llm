#!/usr/bin/env bash
# One-command native run (no Docker): backend :8000 + frontend :3000.
# Creates backend/.venv and installs frontend deps on first run.
set -euo pipefail
cd "$(dirname "$0")/.."

if [ ! -x backend/.venv/bin/uvicorn ]; then
  python3 -m venv backend/.venv
  backend/.venv/bin/pip install -q -r backend/requirements.txt
fi
if [ ! -d frontend/node_modules ]; then
  (cd frontend && npm ci --no-audit --no-fund 2>/dev/null || npm install --no-audit --no-fund)
fi

(cd backend && .venv/bin/uvicorn app.main:app --host 0.0.0.0 --port 8000) &
BACKEND_PID=$!
cleanup() {
  kill "$BACKEND_PID" 2>/dev/null || true
}
trap cleanup EXIT INT TERM

for i in $(seq 1 30); do
  curl -sf http://localhost:8000/health/live >/dev/null && break || sleep 1
done
echo "Backend:  http://localhost:8000/docs  (demo key: sk-demo-local-key-0001, admin: dev-admin-token)"
echo "Frontend: http://localhost:3000"

cd frontend
npm run build
# Foreground (no exec) so the trap above still kills the backend on exit.
npm run start -- -p 3000

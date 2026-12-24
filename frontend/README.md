# Frontend — LLM Semantic Cache Gateway

Next.js (App Router) + TypeScript + Tailwind CSS, dark mode, port 3000.

## Run

```bash
npm install
npm run dev    # http://localhost:3000
npm run build && npm start
```

Backend must be running on port 8000 (see ../CONTRACT.md).

## Environment

| Variable | Default |
| --- | --- |
| `NEXT_PUBLIC_API_URL` | `http://localhost:8000` |
| `NEXT_PUBLIC_ADMIN_TOKEN` | `dev-admin-token` |
| `NEXT_PUBLIC_DEMO_KEY` | `sk-demo-local-key-0001` |

## Pages

- `/` — Overview: live analytics (5s auto-refresh), latency p50/p95, provider
  circuit breakers with chaos toggles and reset.
- `/playground` — Send chat completions (streaming SSE supported), see
  L1/L2/upstream/bypass cache status, latency, cost saved, provider, history.
- `/keys` — List/create/revoke API keys; plaintext shown once at creation.
- `/explorer` — Cache entries, purge (all or per-tenant), audit log.

All data comes from the live gateway API; there is no mock data in the UI.

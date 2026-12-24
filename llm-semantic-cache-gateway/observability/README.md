# Observability

- `prometheus.yml` — scrape config; Prometheus (compose service on
  :9090) scrapes the backend at `backend:8000/metrics` every 10s.
- `grafana/provisioning/` — datasource (Prometheus, uid `prometheus`)
  and dashboard provider, mounted into the Grafana container by
  `docker-compose.yml`.
- `grafana/dashboards/gateway-overview.json` — the provisioned
  "LLM Semantic Cache Gateway" dashboard (Grafana on :3001 locally).

Dashboard panels use the contract metric names: `gateway_requests_total`,
`cache_hits_total` (split by the `layer` label), `cache_latency_seconds`
(histogram p50/p95), `cost_saved_usd_total`, `provider_failovers_total`,
and `circuit_breaker_state` (0 closed, 1 open, 2 half-open, by
`provider` label). If the backend emits different label names, adjust
the `by (...)` clauses in the dashboard JSON.

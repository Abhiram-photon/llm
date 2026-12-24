# Internal build contract (all contributors follow exactly)

Repo: ~/workspace/llm-semantic-cache-gateway

## Backend API (port 8000)
- POST /v1/chat/completions  OpenAI-compatible. Auth: Authorization: Bearer <key>
  Body: {model, messages:[{role,content}], temperature?, stream?, max_tokens?}
  Headers in: X-Cache-Bypass: true|false, X-Cache-TTL: seconds, X-Cache-Threshold: float
  Headers out: X-Request-ID, X-Cache-Status: HIT-L1|HIT-L2|MISS|BYPASS,
    X-Cache-Similarity (L2 only, else omit or 1.0 for L1), X-Provider-Used,
    X-Latency-Ms, X-Cost-Saved-USD
  JSON response: {id, object:"chat.completion", created, model,
    choices:[{index,message:{role,content},finish_reason}],
    usage:{prompt_tokens,completion_tokens,total_tokens}}
  SSE stream: data: {chunk chat.completion.chunk with choices[].delta.content} ... data: [DONE]
- GET /v1/models -> {object:"list", data:[{id,object:"model",owned_by}]}
  Models: mock-llm, gpt-4o-mini (openai), gemini-1.5-flash (gemini), llama-3.1-8b-instant (groq)
- GET /health/live -> {status:"ok"} ; GET /health/ready -> {status, checks:{db,cache,vector}}
- GET /metrics -> Prometheus text. Metrics: gateway_requests_total, cache_hits_total,
  cache_latency_seconds, provider_failovers_total, cost_saved_usd_total, circuit_breaker_state
- Admin (header X-Admin-Token, default env ADMIN_TOKEN=dev-admin-token):
  GET /admin/analytics -> {total_requests, l1_hits, l2_hits, misses, bypasses, hit_ratio,
    cost_saved_usd, cost_spent_usd, latency_ms:{uncached:{p50,p95},l1:{p50,p95},l2:{p50,p95}},
    providers:[{name,state,failures,successes}]}
  GET /admin/keys -> [{id,name,tenant_id,key_prefix,rpm_limit,token_budget_daily,tokens_used_today,revoked,created_at}]
  POST /admin/keys {name,tenant_id?,rpm_limit?,token_budget_daily?} -> {id,...,api_key (plaintext once)}
  DELETE /admin/keys/{id} -> {revoked:true}
  GET /admin/providers -> [{name,state,failures,successes,chaos_enabled}]
  POST /admin/providers/{name}/reset -> {name,state}
  POST /admin/providers/{name}/chaos {enabled:bool} -> {name,chaos_enabled}
  GET /admin/cache/entries?limit=50 -> [{key,tenant_id,model,preview,created_at,ttl_remaining}]
  POST /admin/cache/purge {tenant_id?} -> {purged:int}
  GET /admin/audit?limit=50 -> [{request_id,tenant_id,model,cache_status,provider,latency_ms,
    prompt_tokens,completion_tokens,cost_usd,cost_saved_usd,created_at}]

## Demo seed
On startup if no keys: create tenant "demo" + key from env DEMO_API_KEY default
"sk-demo-local-key-0001" (documented local-only). Admin token default dev-admin-token.

## Semantics
- Namespace: (tenant_id, model, temperature_bucket=round(temp,1), system_prompt_hash)
- L1: SHA256 of normalized payload (model+temp_bucket+messages normalized whitespace/case? NO:
  exact = normalized whitespace only, case-sensitive) within namespace.
- L2: embedding cosine >= threshold (default 0.94, header override) within namespace.
- Guardrails: PII (email, phone, SSN, Luhn card, api-key patterns) or prompt-injection
  signatures in messages => do not write cache (still respond). Cache status stays MISS/BYPASS.
- Rate limit: per-key RPM sliding window + daily token budget; 429 with Retry-After.
- Providers: mock (deterministic, latency env MOCK_LATENCY_MS default 120, streaming, chaos),
  openai/gemini/groq/generic via httpx when API keys env set; failover chain by model prefix
  then mock last only if ALLOW_MOCK_FALLBACK=true (default true locally).
- Circuit breaker per provider: open after 3 consecutive failures, half-open after 10s.
- Cost model: per-1k token prices table in code; cost_saved = full cost on hit.

## Frontend (port 3000)
Next.js App Router TS Tailwind. Env NEXT_PUBLIC_API_URL default http://localhost:8000,
NEXT_PUBLIC_ADMIN_TOKEN default dev-admin-token, NEXT_PUBLIC_DEMO_KEY default sk-demo-local-key-0001.
Pages: / overview, /playground, /keys, /explorer. Dark mode. No external fonts/images.
Use plain fetch client-side. Charts: inline SVG/divs only (no heavy chart lib).

## Rules
Zero TODO/pass-stubs/fake metrics. No hype. Real code only.

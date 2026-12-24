import asyncio
import hashlib
import json
import re
import time
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from datetime import time as dtime
from typing import Any

import structlog
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from sqlalchemy import func, select

from app import guardrails, metrics
from app.auth import generate_key, hash_key, token_matches
from app.cache import CacheEntry
from app.models import ApiKey, Tenant, UsageLog
from app.providers import ProviderError, ProviderResult, estimate_tokens
from app.schemas import ChaosRequest, ChatRequest, CreateKeyRequest, PurgeRequest
from app.semantic_guard import guard_mismatch_reason
from app.state import PROVIDER_ORDER, GatewayState
from app.telemetry import record_cost_telemetry

log: Any = structlog.get_logger("gateway")
router = APIRouter()

MODELS = [
    {"id": "mock-llm", "object": "model", "owned_by": "mock"},
    {"id": "gpt-4o-mini", "object": "model", "owned_by": "openai"},
    {"id": "gemini-1.5-flash", "object": "model", "owned_by": "gemini"},
    {"id": "llama-3.1-8b-instant", "object": "model", "owned_by": "groq"},
]
# USD per 1k tokens (prompt, completion)
COST_TABLE: dict[str, tuple[float, float]] = {
    "mock-llm": (0.0001, 0.0002),
    "gpt-4o-mini": (0.00015, 0.0006),
    "gemini-1.5-flash": (0.000075, 0.0003),
    "llama-3.1-8b-instant": (0.00005, 0.00008),
}
DEFAULT_COST = (0.0002, 0.0004)


def cost_usd(model: str, prompt_tokens: int, completion_tokens: int) -> float:
    p, c = COST_TABLE.get(model, DEFAULT_COST)
    return prompt_tokens / 1000.0 * p + completion_tokens / 1000.0 * c


def state_of(request: Request) -> GatewayState:
    state: GatewayState = request.app.state.gateway
    return state


def primary_provider(model: str) -> str:
    if model == "mock-llm":
        return "mock"
    if model.startswith(("gpt-", "o1", "o3")):
        return "openai"
    if model.startswith("gemini"):
        return "gemini"
    if model.startswith(("llama", "mixtral", "gemma")):
        return "groq"
    return "generic"


def provider_chain(state: GatewayState, model: str) -> list[str]:
    primary = primary_provider(model)
    chain = [primary]
    if primary != "mock" and state.settings.allow_mock_fallback:
        chain.append("mock")
    return chain


async def authenticate(request: Request) -> ApiKey:
    state = state_of(request)
    header = request.headers.get("authorization", "")
    if not header.lower().startswith("bearer "):
        raise HTTPException(status_code=401, detail="missing bearer api key")
    plaintext = header[7:].strip()
    async with state.session_factory() as session:
        key = (
            await session.execute(
                select(ApiKey).where(ApiKey.key_hash == hash_key(plaintext))
            )
        ).scalar_one_or_none()
    if key is None or key.revoked:
        raise HTTPException(status_code=401, detail="invalid api key")
    return key


def require_admin(request: Request) -> None:
    state = state_of(request)
    if not token_matches(request.headers.get("x-admin-token"), state.settings.admin_token):
        raise HTTPException(status_code=401, detail="invalid admin token")


async def tokens_used_today(state: GatewayState, key_id: str) -> int:
    start = datetime.combine(datetime.now(UTC).date(), dtime.min, tzinfo=UTC)
    async with state.session_factory() as session:
        total = (
            await session.execute(
                select(func.coalesce(
                    func.sum(UsageLog.prompt_tokens + UsageLog.completion_tokens), 0
                )).where(UsageLog.api_key_id == key_id, UsageLog.created_at >= start)
            )
        ).scalar_one()
    return int(total) + state.pending_tokens.get(key_id, 0)


async def write_audit(state: GatewayState, row: dict[str, Any]) -> None:
    try:
        async with state.session_factory() as session:
            session.add(UsageLog(**row))
            await session.commit()
    except Exception as exc:  # audit must never break the request path
        log.warning("audit_write_failed", error=str(exc))


def namespace_of(
    tenant_id: str, body: ChatRequest, prompt_version: str = "v1"
) -> str:
    system = "\n".join(m.content for m in body.messages if m.role == "system")
    system_hash = hashlib.sha256(system.encode()).hexdigest()[:16]
    return (
        f"{tenant_id}|{body.model}|{round(body.temperature, 1)}|"
        f"{system_hash}|{prompt_version}"
    )


def l1_key(namespace: str, body: ChatRequest) -> str:
    normalized = "\n".join(
        f"{m.role}:{re.sub(r'\s+', ' ', m.content).strip()}" for m in body.messages
    )
    return hashlib.sha256(f"{namespace}\n{normalized}".encode()).hexdigest()


async def call_providers(
    state: GatewayState, body: ChatRequest
) -> tuple[ProviderResult, str]:
    chain = provider_chain(state, body.model)
    last_error: ProviderError | None = None
    previous: str | None = None
    for name in chain:
        circuit = state.circuits[name]
        metrics.CIRCUIT_STATE.labels(provider=name).set(circuit.gauge_value)
        if not circuit.allow():
            last_error = ProviderError(name, f"circuit open for {name}", 503)
            if previous is not None:
                metrics.FAILOVERS.labels(from_provider=previous, to_provider=name).inc()
            previous = name
            continue
        try:
            result = await state.providers[name].complete(
                body.model, body.messages, body.temperature, body.max_tokens
            )
        except ProviderError as exc:
            circuit.record_failure()
            metrics.CIRCUIT_STATE.labels(provider=name).set(circuit.gauge_value)
            last_error = exc
            previous = name
            continue
        except Exception as exc:
            circuit.record_failure()
            metrics.CIRCUIT_STATE.labels(provider=name).set(circuit.gauge_value)
            last_error = ProviderError(name, str(exc), 502)
            previous = name
            continue
        circuit.record_success()
        metrics.CIRCUIT_STATE.labels(provider=name).set(circuit.gauge_value)
        if previous is not None:
            metrics.FAILOVERS.labels(from_provider=previous, to_provider=name).inc()
        return result, name
    raise last_error or ProviderError("none", "no provider available", 502)


@router.post("/v1/chat/completions")
async def chat_completions(body: ChatRequest, request: Request) -> Response:
    tracer = request.app.state.tracer
    with tracer.start_as_current_span("chat.completions"):
        return await _chat_completions(body, request)


async def _chat_completions(body: ChatRequest, request: Request) -> Response:
    state = state_of(request)
    started = time.perf_counter()
    request_id = str(getattr(request.state, "request_id", uuid.uuid4()))
    api_key = await authenticate(request)

    bypass = request.headers.get("x-cache-bypass", "false").lower() == "true"
    prompt_version = request.headers.get("x-prompt-version", "v1").strip() or "v1"
    if len(prompt_version) > 64 or not re.fullmatch(
        r"[A-Za-z0-9][A-Za-z0-9._-]*", prompt_version
    ):
        raise HTTPException(status_code=422, detail="invalid X-Prompt-Version header")
    try:
        ttl = int(request.headers.get("x-cache-ttl", state.settings.cache_ttl_seconds))
        threshold = float(
            request.headers.get("x-cache-threshold", state.settings.cache_threshold)
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="invalid cache header") from exc
    if not 0.0 <= threshold <= 1.0 or ttl <= 0:
        raise HTTPException(status_code=422, detail="cache header out of range")

    # Daily token budget (DB + queued audit rows) before reserving, so a
    # rejection here never leaks an RPM/TPM/USD reservation.
    if await tokens_used_today(state, api_key.id) >= api_key.token_budget_daily:
        return JSONResponse(
            status_code=429,
            content={"detail": "daily token budget exceeded"},
            headers={"Retry-After": "3600", "X-Request-ID": request_id},
        )
    # Atomic RPM + TPM-estimate + daily-USD pre-check with reservation;
    # reconciled with actuals via charge() once the result is known.
    prompt_estimate = sum(estimate_tokens(m.content) for m in body.messages)
    completion_estimate = body.max_tokens or 0
    decision = await state.rate_limiter.pre_check(
        api_key.id,
        api_key.rpm_limit,
        api_key.tpm_limit,
        api_key.daily_usd_budget,
        prompt_estimate + completion_estimate,
        cost_usd(body.model, prompt_estimate, completion_estimate),
    )
    if not decision.allowed:
        return JSONResponse(
            status_code=429,
            content={"detail": f"rate limit exceeded: {decision.limit} limit exceeded"},
            headers={
                "Retry-After": str(max(1, decision.retry_after)),
                "X-Request-ID": request_id,
            },
        )
    reservation_id = decision.reservation_id or ""

    namespace = namespace_of(api_key.tenant_id, body, prompt_version)
    key = l1_key(namespace, body)
    blocked = guardrails.scan([m.content for m in body.messages])
    cache_status = "BYPASS" if bypass else "MISS"
    similarity: float | None = None
    entry: CacheEntry | None = None
    result: ProviderResult | None = None
    provider_used = ""
    embed_text = "\n".join(m.content for m in body.messages if m.role != "system")

    if not bypass and not blocked:
        t0 = time.perf_counter()
        entry = await state.cache.get_l1(key)
        metrics.CACHE_LATENCY.labels(level="l1").observe(time.perf_counter() - t0)
        if entry is not None:
            cache_status, similarity = "HIT-L1", 1.0
        else:
            vector = await state.embeddings.embed(embed_text)
            t0 = time.perf_counter()
            candidates = await state.cache.search_l2_candidates(
                namespace, vector, threshold, limit=5
            )
            metrics.CACHE_LATENCY.labels(level="l2").observe(time.perf_counter() - t0)
            for candidate, score in candidates:
                reason = guard_mismatch_reason(
                    embed_text, candidate.prompt_text or candidate.preview
                )
                if reason is not None:
                    log.info(
                        "l2_guard_blocked", request_id=request_id,
                        similarity=round(score, 4), reason=reason,
                    )
                    continue
                entry, similarity = candidate, score
                cache_status = "HIT-L2"
                break

    if entry is not None:
        result = ProviderResult(entry.content, entry.prompt_tokens, entry.completion_tokens)
        provider_used = entry.provider
    else:
        try:
            result, provider_used = await call_providers(state, body)
        except ProviderError as exc:
            await state.rate_limiter.charge(
                api_key.id, reservation_id, decision.day, 0, 0.0
            )
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        if not bypass and not blocked:
            vector = await state.embeddings.embed(embed_text)
            last_user = next(
                (m.content for m in reversed(body.messages) if m.role == "user"), ""
            )
            await state.cache.put(
                CacheEntry(
                    key=key, namespace=namespace, tenant_id=api_key.tenant_id,
                    model=body.model, preview=last_user[:120], content=result.content,
                    prompt_tokens=result.prompt_tokens,
                    completion_tokens=result.completion_tokens,
                    provider=provider_used, created_at=time.time(), ttl_seconds=ttl,
                    embedding=vector, prompt_version=prompt_version,
                    prompt_text=embed_text,
                )
            )

    latency_ms = (time.perf_counter() - started) * 1000.0
    full_cost = cost_usd(body.model, result.prompt_tokens, result.completion_tokens)
    is_hit = cache_status in {"HIT-L1", "HIT-L2"}
    spent = 0.0 if is_hit else full_cost
    saved = full_cost if is_hit else 0.0
    # Post-charge actual tokens + cost against the reservation.
    await state.rate_limiter.charge(
        api_key.id, reservation_id, decision.day,
        result.prompt_tokens + result.completion_tokens, spent,
    )
    cache_layer = (
        "l1" if cache_status == "HIT-L1"
        else "l2" if cache_status == "HIT-L2"
        else "bypass" if cache_status == "BYPASS"
        else "miss"
    )
    record_cost_telemetry(cache_layer, saved)
    metrics.REQUESTS.labels(
        model=body.model, cache_status=cache_status, provider=provider_used
    ).inc()
    # Hot-path isolation: enqueue only; the background worker inserts.
    state.enqueue_audit(
        {
            "request_id": request_id, "tenant_id": api_key.tenant_id,
            "api_key_id": api_key.id, "model": body.model,
            "cache_status": cache_status, "provider": provider_used,
            "latency_ms": latency_ms, "prompt_tokens": result.prompt_tokens,
            "completion_tokens": result.completion_tokens,
            "cost_usd": spent, "cost_saved_usd": saved,
        }
    )
    log.info(
        "chat_completion", request_id=request_id, tenant_id=api_key.tenant_id,
        model=body.model, cache_status=cache_status, provider=provider_used,
        latency_ms=round(latency_ms, 2), guardrails=blocked,
        prompt_version=prompt_version,
    )
    headers = {
        "X-Request-ID": request_id,
        "X-Cache-Status": cache_status,
        "X-Provider-Used": provider_used,
        "X-Latency-Ms": f"{latency_ms:.2f}",
        "X-Cost-Saved-USD": f"{saved:.8f}",
        "X-Prompt-Version": prompt_version,
    }
    if similarity is not None:
        headers["X-Cache-Similarity"] = f"{similarity:.4f}"
    completion_id = f"chatcmpl-{uuid.uuid4().hex[:24]}"
    created = int(time.time())

    if body.stream:
        # Cached (and miss) replay as OpenAI SSE: role chunk, content
        # delta pieces reassembling byte-identically to the non-stream
        # content, finish_reason=stop chunk, then [DONE].
        content = result.content
        model = body.model

        async def sse() -> AsyncIterator[str]:
            def chunk(delta: dict[str, Any], finish: str | None) -> str:
                payload = {
                    "id": completion_id, "object": "chat.completion.chunk",
                    "created": created, "model": model,
                    "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
                }
                return f"data: {json.dumps(payload)}\n\n"

            yield chunk({"role": "assistant", "content": ""}, None)
            words = content.split(" ")
            for i, word in enumerate(words):
                yield chunk({"content": word if i == len(words) - 1 else word + " "}, None)
                await asyncio.sleep(0.005)
            yield chunk({}, "stop")
            yield "data: [DONE]\n\n"

        return StreamingResponse(sse(), media_type="text/event-stream", headers=headers)

    return JSONResponse(
        content={
            "id": completion_id, "object": "chat.completion", "created": created,
            "model": body.model,
            "choices": [{
                "index": 0,
                "message": {"role": "assistant", "content": result.content},
                "finish_reason": "stop",
            }],
            "usage": {
                "prompt_tokens": result.prompt_tokens,
                "completion_tokens": result.completion_tokens,
                "total_tokens": result.prompt_tokens + result.completion_tokens,
            },
        },
        headers=headers,
    )


@router.get("/v1/models")
async def list_models(request: Request) -> dict[str, Any]:
    await authenticate(request)
    return {"object": "list", "data": MODELS}


@router.get("/health/live")
async def health_live() -> dict[str, str]:
    return {"status": "ok"}


@router.get("/health/ready")
async def health_ready(request: Request) -> dict[str, Any]:
    state = state_of(request)
    checks: dict[str, str] = {}
    try:
        async with state.session_factory() as session:
            await session.execute(select(func.count()).select_from(Tenant))
        checks["db"] = "ok"
    except Exception:
        checks["db"] = "error"
    try:
        checks["cache"] = "ok" if await state.cache.l1.health() else "error"
    except Exception:
        checks["cache"] = "error"
    try:
        checks["vector"] = "ok" if await state.cache.vector.health() else "error"
    except Exception:
        checks["vector"] = "error"
    checks["embedding"] = state.embeddings.mode
    checks["audit_queue_depth"] = str(state.audit_queue.qsize())
    checks["cache_backend"] = state.cache.l1_name
    checks["vector_backend"] = state.cache.l2_name
    status = "ok" if all(checks[k] == "ok" for k in ("db", "cache", "vector")) else "degraded"
    return {
        "status": status,
        "checks": checks,
        "audit_queue_depth": state.audit_queue.qsize(),
    }


@router.get("/metrics")
async def prometheus_metrics() -> Response:
    body, content_type = metrics.render()
    return Response(content=body, media_type=content_type)


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, int(round(pct / 100.0 * (len(ordered) - 1)))))
    return round(ordered[idx], 2)


def _provider_rows(state: GatewayState) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for name in PROVIDER_ORDER:
        circuit = state.circuits[name]
        circuit.allow()  # refresh half-open state for reporting
        rows.append({
            "name": name, "state": circuit.state, "failures": circuit.failures,
            "successes": circuit.successes,
            "chaos_enabled": state.providers[name].chaos_enabled,
        })
    return rows


@router.get("/admin/analytics")
async def admin_analytics(request: Request) -> dict[str, Any]:
    require_admin(request)
    state = state_of(request)
    await state.flush_audit()
    async with state.session_factory() as session:
        logs = list((await session.execute(select(UsageLog))).scalars().all())
    total = len(logs)
    l1 = sum(1 for r in logs if r.cache_status == "HIT-L1")
    l2 = sum(1 for r in logs if r.cache_status == "HIT-L2")
    misses = sum(1 for r in logs if r.cache_status == "MISS")
    bypasses = sum(1 for r in logs if r.cache_status == "BYPASS")

    def lat(statuses: set[str]) -> dict[str, float]:
        vals = [r.latency_ms for r in logs if r.cache_status in statuses]
        return {"p50": _percentile(vals, 50), "p95": _percentile(vals, 95)}

    return {
        "total_requests": total, "l1_hits": l1, "l2_hits": l2, "misses": misses,
        "bypasses": bypasses,
        "hit_ratio": round((l1 + l2) / total, 4) if total else 0.0,
        "cost_saved_usd": round(sum(r.cost_saved_usd for r in logs), 8),
        "cost_spent_usd": round(sum(r.cost_usd for r in logs), 8),
        "latency_ms": {
            "uncached": lat({"MISS", "BYPASS"}), "l1": lat({"HIT-L1"}), "l2": lat({"HIT-L2"}),
        },
        "providers": [
            {k: row[k] for k in ("name", "state", "failures", "successes")}
            for row in _provider_rows(state)
        ],
    }


async def _key_row(state: GatewayState, key: ApiKey) -> dict[str, Any]:
    return {
        "id": key.id, "name": key.name, "tenant_id": key.tenant_id,
        "key_prefix": key.key_prefix, "rpm_limit": key.rpm_limit,
        "tpm_limit": key.tpm_limit,
        "token_budget_daily": key.token_budget_daily,
        "daily_usd_budget": key.daily_usd_budget,
        "tokens_used_today": await tokens_used_today(state, key.id),
        "revoked": key.revoked,
        "created_at": key.created_at.isoformat() if key.created_at else None,
    }


@router.get("/admin/keys")
async def admin_list_keys(request: Request) -> list[dict[str, Any]]:
    require_admin(request)
    state = state_of(request)
    async with state.session_factory() as session:
        keys = list((await session.execute(
            select(ApiKey).order_by(ApiKey.created_at))).scalars().all())
    return [await _key_row(state, k) for k in keys]


@router.post("/admin/keys")
async def admin_create_key(body: CreateKeyRequest, request: Request) -> dict[str, Any]:
    require_admin(request)
    state = state_of(request)
    tenant_id = body.tenant_id or "demo"
    plaintext = generate_key()
    key = ApiKey(
        id=str(uuid.uuid4()), name=body.name, tenant_id=tenant_id,
        key_hash=hash_key(plaintext), key_prefix=plaintext[:12],
        rpm_limit=body.rpm_limit if body.rpm_limit is not None else 60,
        tpm_limit=body.tpm_limit if body.tpm_limit is not None else 100000,
        token_budget_daily=(
            body.token_budget_daily if body.token_budget_daily is not None else 100000
        ),
        daily_usd_budget=(
            body.daily_usd_budget if body.daily_usd_budget is not None else 10.0
        ),
        revoked=False,
    )
    async with state.session_factory() as session:
        if await session.get(Tenant, tenant_id) is None:
            session.add(Tenant(id=tenant_id, name=tenant_id))
            await session.flush()
        session.add(key)
        await session.commit()
        await session.refresh(key)
    row = await _key_row(state, key)
    row["api_key"] = plaintext
    return row


@router.delete("/admin/keys/{key_id}")
async def admin_delete_key(key_id: str, request: Request) -> dict[str, Any]:
    require_admin(request)
    state = state_of(request)
    async with state.session_factory() as session:
        key = await session.get(ApiKey, key_id)
        if key is None:
            raise HTTPException(status_code=404, detail="key not found")
        key.revoked = True
        await session.commit()
    return {"revoked": True}


@router.get("/admin/providers")
async def admin_providers(request: Request) -> list[dict[str, Any]]:
    require_admin(request)
    return _provider_rows(state_of(request))


@router.post("/admin/providers/{name}/reset")
async def admin_provider_reset(name: str, request: Request) -> dict[str, Any]:
    require_admin(request)
    state = state_of(request)
    if name not in state.circuits:
        raise HTTPException(status_code=404, detail="provider not found")
    state.circuits[name].reset()
    metrics.CIRCUIT_STATE.labels(provider=name).set(0)
    return {"name": name, "state": state.circuits[name].state}


@router.post("/admin/providers/{name}/chaos")
async def admin_provider_chaos(
    name: str, body: ChaosRequest, request: Request
) -> dict[str, Any]:
    require_admin(request)
    state = state_of(request)
    if name not in state.providers:
        raise HTTPException(status_code=404, detail="provider not found")
    state.providers[name].chaos_enabled = body.enabled
    return {"name": name, "chaos_enabled": body.enabled}


@router.get("/admin/cache/entries")
async def admin_cache_entries(request: Request, limit: int = 50) -> list[dict[str, Any]]:
    require_admin(request)
    state = state_of(request)
    entries = await state.cache.list_entries(max(1, min(limit, 500)))
    now = time.time()
    return [
        {
            "key": e.key, "tenant_id": e.tenant_id, "model": e.model,
            "prompt_version": e.prompt_version,
            "preview": e.preview,
            "created_at": datetime.fromtimestamp(e.created_at, tz=UTC).isoformat(),
            "ttl_remaining": max(0, int(e.expires_at - now)),
        }
        for e in entries
    ]


@router.post("/admin/cache/purge")
async def admin_cache_purge(body: PurgeRequest, request: Request) -> dict[str, Any]:
    require_admin(request)
    state = state_of(request)
    purged = await state.cache.purge(body.tenant_id)
    return {"purged": purged}


@router.delete("/admin/cache")
async def admin_cache_delete_prompt_version(
    request: Request, prompt_version: str
) -> dict[str, Any]:
    """Purge every cache entry stored under one prompt version.

    Cross-tenant by design: prompt-version invalidation is how a bad
    prompt rollout (or poisoned entries written under it) is rolled
    back everywhere at once.  Admin-token auth required.
    """
    require_admin(request)
    state = state_of(request)
    purged = await state.cache.purge_prompt_version(prompt_version)
    log.info("cache_purge_prompt_version", prompt_version=prompt_version, purged=purged)
    return {"purged": purged}


@router.get("/admin/audit")
async def admin_audit(request: Request, limit: int = 50) -> list[dict[str, Any]]:
    require_admin(request)
    state = state_of(request)
    await state.flush_audit()
    async with state.session_factory() as session:
        rows = list((await session.execute(
            select(UsageLog).order_by(UsageLog.id.desc())
            .limit(max(1, min(limit, 500)))
        )).scalars().all())
    return [
        {
            "request_id": r.request_id, "tenant_id": r.tenant_id, "model": r.model,
            "cache_status": r.cache_status, "provider": r.provider,
            "latency_ms": round(r.latency_ms, 2), "prompt_tokens": r.prompt_tokens,
            "completion_tokens": r.completion_tokens, "cost_usd": r.cost_usd,
            "cost_saved_usd": r.cost_saved_usd,
            "created_at": r.created_at.isoformat() if r.created_at else None,
        }
        for r in rows
    ]

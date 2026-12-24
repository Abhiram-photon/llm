import math
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import structlog
from fastapi import FastAPI, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app.config import DEFAULT_CORS_ORIGINS, Settings
from app.routes import router
from app.state import GatewayState
from app.telemetry import setup_telemetry

structlog.configure(
    processors=[
        structlog.processors.add_log_level,
        structlog.processors.TimeStamper(fmt="iso"),
        structlog.processors.JSONRenderer(),
    ]
)
log: Any = structlog.get_logger("gateway")

# Chat payloads are small JSON documents; cap the declared body size so a
# multi-megabyte request is rejected before it is parsed/embedded.
MAX_BODY_BYTES = 1_000_000


def create_app(settings: Settings | None = None) -> FastAPI:
    resolved = settings or Settings.from_env()
    tracer = setup_telemetry(resolved.otel_console)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        state = GatewayState(resolved)
        app.state.gateway = state
        await state.init_db_and_seed()
        state.start_audit_worker()
        if (
            resolved.admin_token == "dev-admin-token"
            or resolved.demo_api_key == "sk-demo-local-key-0001"
        ):
            log.warning(
                "insecure_local_defaults_in_use",
                detail=(
                    "ADMIN_TOKEN and/or DEMO_API_KEY still have their local "
                    "development default values; set real values outside localhost"
                ),
            )
        log.info(
            "gateway_started", cache_backend=state.cache.l1_name,
            vector_backend=state.cache.l2_name, embedding=state.embeddings.mode,
        )
        yield
        await state.close()

    app = FastAPI(title="LLM Semantic Cache Gateway", lifespan=lifespan)
    app.state.tracer = tracer
    app.add_middleware(
        CORSMiddleware,
        allow_origins=resolved.cors_origin_list or DEFAULT_CORS_ORIGINS.split(","),
        allow_credentials=True,
        allow_methods=["GET", "POST", "DELETE", "OPTIONS"],
        allow_headers=[
            "Authorization", "Content-Type", "X-Admin-Token",
            "X-Cache-Bypass", "X-Cache-TTL", "X-Cache-Threshold",
            "X-Prompt-Version", "X-Request-ID",
        ],
        expose_headers=[
            "X-Request-ID", "X-Cache-Status", "X-Cache-Similarity",
            "X-Provider-Used", "X-Latency-Ms", "X-Cost-Saved-USD", "Retry-After",
            "X-Prompt-Version",
        ],
    )

    @app.exception_handler(Exception)
    async def unhandled_exception_handler(request: Request, exc: Exception) -> Response:
        # Last-resort handler: log with request id, return a generic body.
        # Exception text/tracebacks never reach the client.
        request_id = getattr(request.state, "request_id", None) or str(uuid.uuid4())
        log.error(
            "unhandled_exception", request_id=request_id, path=request.url.path,
            error_type=type(exc).__name__, error=str(exc),
        )
        return JSONResponse(
            status_code=500,
            content={"detail": "internal server error"},
            headers={
                "X-Request-ID": request_id,
                "X-Content-Type-Options": "nosniff",
            },
        )

    @app.exception_handler(RequestValidationError)
    async def validation_exception_handler(
        request: Request, exc: RequestValidationError
    ) -> Response:
        # FastAPI's default 422 body embeds the offending input value.
        # For NaN/Infinity inputs that value is not JSON-serializable and
        # building the error response itself raises (turning a 422 into a
        # 500). Emit loc/type/msg (ctx sanitized) and drop raw input.
        def sanitize(value: Any) -> Any:
            if isinstance(value, float) and not math.isfinite(value):
                return str(value)
            if isinstance(value, dict):
                return {k: sanitize(v) for k, v in value.items()}
            if isinstance(value, (list, tuple)):
                return [sanitize(v) for v in value]
            if value is None or isinstance(value, (str, int, bool)):
                return value
            if isinstance(value, float):
                return value
            # e.g. ValueError instances inside a validator error's ctx
            return str(value)

        errors = [
            {
                "type": err.get("type"),
                "loc": [str(part) for part in err.get("loc", ())],
                "msg": err.get("msg"),
                **({"ctx": sanitize(err["ctx"])} if "ctx" in err else {}),
            }
            for err in exc.errors()
        ]
        return JSONResponse(status_code=422, content={"detail": errors})

    @app.middleware("http")
    async def request_id_middleware(request: Request, call_next: Any) -> Response:
        request_id = request.headers.get("x-request-id") or str(uuid.uuid4())
        request.state.request_id = request_id
        content_length = request.headers.get("content-length")
        if content_length is not None:
            try:
                too_large = int(content_length) > MAX_BODY_BYTES
            except ValueError:
                too_large = False
            if too_large:
                return JSONResponse(
                    status_code=413,
                    content={"detail": "request body too large"},
                    headers={"X-Request-ID": request_id},
                )
        started = time.perf_counter()
        with tracer.start_as_current_span(f"{request.method} {request.url.path}"):
            response: Response = await call_next(request)
        response.headers.setdefault("X-Request-ID", request_id)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        if request.url.path.startswith("/admin"):
            response.headers.setdefault("Cache-Control", "no-store")
        log.info(
            "http_request", request_id=request_id, method=request.method,
            path=request.url.path, status=response.status_code,
            latency_ms=round((time.perf_counter() - started) * 1000.0, 2),
        )
        return response

    app.include_router(router)
    return app


app = create_app()

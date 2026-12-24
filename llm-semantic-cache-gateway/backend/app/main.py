import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import structlog
from fastapi import FastAPI, Request, Response
from fastapi.middleware.cors import CORSMiddleware

from app.config import Settings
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


def create_app(settings: Settings | None = None) -> FastAPI:
    resolved = settings or Settings.from_env()
    tracer = setup_telemetry(resolved.otel_console)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        state = GatewayState(resolved)
        app.state.gateway = state
        await state.init_db_and_seed()
        state.start_audit_worker()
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
        allow_origins=["http://localhost:3000", "http://127.0.0.1:3000"],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
        expose_headers=[
            "X-Request-ID", "X-Cache-Status", "X-Cache-Similarity",
            "X-Provider-Used", "X-Latency-Ms", "X-Cost-Saved-USD", "Retry-After",
            "X-Prompt-Version",
        ],
    )

    @app.middleware("http")
    async def request_id_middleware(request: Request, call_next: Any) -> Response:
        request_id = request.headers.get("x-request-id") or str(uuid.uuid4())
        request.state.request_id = request_id
        started = time.perf_counter()
        with tracer.start_as_current_span(f"{request.method} {request.url.path}"):
            response: Response = await call_next(request)
        response.headers.setdefault("X-Request-ID", request_id)
        log.info(
            "http_request", request_id=request_id, method=request.method,
            path=request.url.path, status=response.status_code,
            latency_ms=round((time.perf_counter() - started) * 1000.0, 2),
        )
        return response

    app.include_router(router)
    return app


app = create_app()

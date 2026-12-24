from typing import Any

from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, ConsoleSpanExporter

from app import metrics


def setup_telemetry(console: bool) -> Any:
    provider = TracerProvider()
    if console:
        provider.add_span_processor(BatchSpanProcessor(ConsoleSpanExporter()))
    # Without a processor spans are created but exported nowhere (no-op sink).
    trace.set_tracer_provider(provider)
    return trace.get_tracer("llm-semantic-cache-gateway")


def record_cost_telemetry(cache_layer: str, cost_saved_usd: float) -> None:
    """Single code path for cache/cost telemetry on the chat route.

    Sets the OTel span attributes ``cache_layer`` (l1|l2|miss|bypass)
    and ``cost_saved_usd`` on the current span (created per request in
    ``app.main`` middleware and for the chat handler itself), and
    increments the Prometheus counters ``cache_hits_total{layer}`` and
    ``cost_saved_usd_total``.  Keeping both sinks behind this one call
    guarantees traces and metrics can never disagree about a hit.
    """
    span = trace.get_current_span()
    span.set_attribute("cache_layer", cache_layer)
    span.set_attribute("cost_saved_usd", cost_saved_usd)
    if cache_layer in {"l1", "l2"}:
        metrics.CACHE_HITS.labels(layer=cache_layer).inc()
    if cost_saved_usd > 0:
        metrics.COST_SAVED.inc(cost_saved_usd)

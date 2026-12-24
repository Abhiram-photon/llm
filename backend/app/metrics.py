from prometheus_client import CONTENT_TYPE_LATEST, Counter, Gauge, Histogram, generate_latest

REQUESTS = Counter(
    "gateway_requests_total", "Gateway chat requests", ["model", "cache_status", "provider"]
)
CACHE_HITS = Counter("cache_hits_total", "Cache hits by layer", ["layer"])
CACHE_LATENCY = Histogram(
    "cache_latency_seconds", "Cache lookup latency", ["level"],
    buckets=(0.001, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5),
)
FAILOVERS = Counter(
    "provider_failovers_total", "Provider failovers", ["from_provider", "to_provider"]
)
COST_SAVED = Counter("cost_saved_usd_total", "USD saved by cache hits")
CIRCUIT_STATE = Gauge(
    "circuit_breaker_state", "0=closed 1=open 2=half_open", ["provider"]
)
AUDIT_DROPPED = Counter(
    "audit_dropped_total",
    "Usage/audit rows dropped because the bounded audit queue was full",
)
AUDIT_QUEUE_DEPTH = Gauge(
    "audit_queue_depth", "Pending usage/audit rows waiting for DB insert"
)


def render() -> tuple[bytes, str]:
    return generate_latest(), CONTENT_TYPE_LATEST

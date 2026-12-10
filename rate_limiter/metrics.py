"""Prometheus metrics (process-wide default registry).

One uvicorn worker per container: scale with replicas, and Prometheus scrapes
each one. Multi-worker processes would need PROMETHEUS_MULTIPROC_DIR.
"""

from prometheus_client import Counter, Gauge, Histogram

# Sub-millisecond buckets: the limiter's whole point is to be cheap.
LATENCY_BUCKETS = (0.0001, 0.00025, 0.0005, 0.001, 0.0025, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0)

REQUESTS = Counter(
  "rate_limit_requests_total",
  "Rate limit decisions.",
  ["decision", "strategy"],
)
REDIS_LATENCY = Histogram(
  "rate_limit_redis_latency_seconds",
  "Round-trip time of one EVALSHA, including NOSCRIPT reloads.",
  ["strategy"],
  buckets=LATENCY_BUCKETS,
)
FALLBACK = Counter(
  "rate_limit_fallback_total",
  "Decisions made by the failure-mode fallback instead of the backend.",
  ["reason", "mode"],
)
CHECK_DURATION = Histogram(
  "rate_limit_check_duration_seconds",
  "Time the limiter adds to a request (backend call or fallback).",
  ["strategy"],
  buckets=LATENCY_BUCKETS,
)
SCRIPT_RELOADS = Counter("rate_limit_script_reloads_total", "Lua scripts reloaded after NOSCRIPT.")
BREAKER_OPENS = Counter("rate_limit_circuit_opens_total", "Times the circuit breaker opened.")
BACKEND_ERRORS = Counter(
  "rate_limit_backend_errors_total", "Backend calls that failed, by exception type.", ["error"]
)
BREAKER_STATE = Gauge("rate_limit_circuit_state", "Circuit breaker: 0 closed, 1 half-open, 2 open.")

HTTP_REQUESTS = Counter("http_requests_total", "HTTP requests.", ["method", "route", "status"])
HTTP_DURATION = Histogram(
  "http_request_duration_seconds",
  "HTTP request duration.",
  ["method", "route"],
  buckets=LATENCY_BUCKETS,
)

BREAKER_STATE_VALUES = {"closed": 0, "half_open": 1, "open": 2}
SHED = Counter("http_requests_shed_total", "Requests answered 503 by load shedding before any work.")

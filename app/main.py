import logging
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import cast

from fastapi import FastAPI
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest

from rate_limiter.backends.base import RateLimitBackend
from rate_limiter.backends.memory import InMemoryBackend
from rate_limiter.config import FailureMode, RateLimitConfig, Strategy
from rate_limiter.limiter import RateLimiter
from rate_limiter.middleware import RateLimitMiddleware, make_key_func, parse_networks
from rate_limiter.observability import RequestContextMiddleware, configure_logging
from rate_limiter.problem import problem_body
from rate_limiter.shedding import LoadShedMiddleware
from rate_limiter.tracing import instrument_app, shutdown_tracing

STATIC_DIR = Path(__file__).parent / "static"
EXEMPT_PATHS = {
  "/",
  "/health",
  "/healthz",
  "/readyz",
  "/api/config",
  "/docs",
  "/redoc",
  "/openapi.json",
}

logger = logging.getLogger("rate_limiter.app")

# Demo keys are built into a set at startup; a typo like 1000000 should fail fast.
MAX_DEMO_KEYS = 1000


def _env_bool(name: str, default: str = "false") -> bool:
  return os.getenv(name, default).lower() in {"1", "true", "yes"}


def _env_list(name: str) -> list[str]:
  return [v.strip() for v in os.getenv(name, "").split(",") if v.strip()]


def create_app(
  max_requests: int | None = None,
  window_seconds: int | None = None,
  use_redis: bool | None = None,
  redis_url: str | None = None,
  strategy: str | None = None,
  failure_mode: str | None = None,
  backend: RateLimitBackend | None = None,
  api_keys: list[str] | None = None,
  trusted_proxies: list[str] | None = None,
  metrics_enabled: bool | None = None,
  demo_keys: int | None = None,
  max_in_flight: int | None = None,
) -> FastAPI:
  config = RateLimitConfig(
    max_requests=max_requests if max_requests is not None else int(os.getenv("RATE_LIMIT_MAX", "10")),
    window_seconds=(
      window_seconds if window_seconds is not None else int(os.getenv("RATE_LIMIT_WINDOW", "60"))
    ),
    strategy=cast(Strategy, strategy or os.getenv("RATE_LIMIT_STRATEGY", "sliding_window")),
    failure_mode=cast(FailureMode, failure_mode or os.getenv("RATE_LIMIT_FAILURE_MODE", "open")),
    backend_timeout_seconds=float(os.getenv("RATE_LIMIT_BACKEND_TIMEOUT", "0.25")),
    breaker_failure_rate=float(os.getenv("RATE_LIMIT_BREAKER_FAILURE_RATE", "0.5")),
    breaker_min_calls=int(os.getenv("RATE_LIMIT_BREAKER_MIN_CALLS", "20")),
    breaker_window_seconds=float(os.getenv("RATE_LIMIT_BREAKER_WINDOW", "10")),
    breaker_reset_seconds=float(os.getenv("RATE_LIMIT_BREAKER_RESET", "5")),
    breaker_consecutive_failures=int(os.getenv("RATE_LIMIT_BREAKER_CONSECUTIVE_FAILURES", "5")),
  )

  if backend is None:
    if use_redis is None:
      use_redis = _env_bool("USE_REDIS")
    if use_redis:
      from redis.asyncio import BlockingConnectionPool, Redis

      from rate_limiter.backends.redis_backend import RedisBackend

      url = redis_url or os.getenv("REDIS_URL") or "redis://localhost:6379/0"
      backend = RedisBackend(
        Redis(
          # Blocking pool: past max_connections a caller waits for a free
          # connection instead of getting MaxConnectionsError. The default
          # non-blocking pool raised at 100 in-flight calls, which tripped the
          # breaker into fail-open under load (ADR-011). The limiter's own
          # timeout still bounds the wait.
          connection_pool=BlockingConnectionPool.from_url(
            url,
            max_connections=int(os.getenv("REDIS_MAX_CONNECTIONS", "64")),
            timeout=config.backend_timeout_seconds,
            socket_timeout=config.backend_timeout_seconds,
            socket_connect_timeout=config.backend_timeout_seconds,
          )
        )
      )
    else:
      backend = InMemoryBackend()

  limiter = RateLimiter(backend, config)
  if metrics_enabled is None:
    metrics_enabled = _env_bool("METRICS_ENABLED")
  exempt = EXEMPT_PATHS | ({"/metrics"} if metrics_enabled else set())
  if demo_keys is None:
    demo_keys = int(os.getenv("RATE_LIMIT_DEMO_KEYS", "0"))
  if not 0 <= demo_keys <= MAX_DEMO_KEYS:
    raise ValueError(f"RATE_LIMIT_DEMO_KEYS must be 0..{MAX_DEMO_KEYS}, got {demo_keys}")
  # Public demo keys (ADR-010): the dashboard gives each visitor one of
  # demo-1..demo-N, so visitors get separate buckets. Off unless N > 0.
  listed_keys = [
    *(api_keys if api_keys is not None else _env_list("RATE_LIMIT_API_KEYS")),
    *(f"demo-{i}" for i in range(1, demo_keys + 1)),
  ]
  key_func = make_key_func(
    listed_keys,
    parse_networks(trusted_proxies if trusted_proxies is not None else _env_list("TRUSTED_PROXIES")),
  )

  @asynccontextmanager
  async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    logger.info(
      "startup",
      extra={
        "fields": {
          "backend": backend.name,
          "strategy": config.strategy,
          "failure_mode": config.failure_mode,
        }
      },
    )
    yield
    # Uvicorn calls this after it has stopped accepting connections and drained
    # in-flight requests (SIGTERM / SIGINT), so closing the pool here is safe.
    logger.info("shutdown: closing backend")
    await limiter.close()
    shutdown_tracing()

  app = FastAPI(title="Rate Limiter", lifespan=lifespan)
  app.state.limiter = limiter
  app.add_middleware(RateLimitMiddleware, limiter=limiter, key_func=key_func, exempt_paths=exempt)
  # Shed before the limiter: a shed request costs no limiter or Redis work (ADR-012).
  if max_in_flight is None:
    max_in_flight = int(os.getenv("MAX_IN_FLIGHT", "0"))
  app.add_middleware(
    LoadShedMiddleware,
    max_in_flight=max_in_flight,
    exempt_paths=frozenset({"/healthz", "/readyz", "/health", "/metrics"}),
  )
  # Outermost of ours, so every response (429, fail-closed 503, shed 503, 500) gets
  # a request ID, an access log line and the RED metrics (ADR-014).
  app.add_middleware(RequestContextMiddleware)
  instrument_app(app)
  if STATIC_DIR.is_dir():
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

  @app.get("/", include_in_schema=False)
  async def dashboard() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html")

  @app.get("/healthz")
  async def healthz() -> dict[str, str]:
    """Liveness: the process is up. Never checks dependencies."""
    return {"status": "ok"}

  # Kept for the dashboard and older clients.
  app.add_api_route("/health", healthz, methods=["GET"], include_in_schema=False)

  @app.get("/readyz", response_model=None)
  async def readyz() -> Response:
    """Readiness: the backend answers a PING within the timeout."""
    if await limiter.ready():
      return JSONResponse({"status": "ready", "backend": backend.name})
    body = problem_body(
      503,
      "Service Unavailable",
      f"{backend.name} backend did not answer PING",
      instance="/readyz",
      backend=backend.name,
      breaker=limiter.breaker.state,
    )
    return Response(body, status_code=503, media_type="application/problem+json")

  if metrics_enabled:
    # Off by default: an unauthenticated, unthrottled /metrics should only exist
    # where the network is private (compose, CI), never on the public demo.
    @app.get("/metrics", include_in_schema=False)
    async def prometheus_metrics() -> Response:
      return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)

  @app.get("/api/config")
  async def api_config() -> dict[str, int | str]:
    return {
      "algorithm": config.strategy,
      "max_requests": config.max_requests,
      "window_seconds": config.window_seconds,
      "backend": backend.name,
      "failure_mode": config.failure_mode,
      "demo_keys": demo_keys,
    }

  @app.get("/api/resource")
  async def resource() -> dict[str, str]:
    return {"message": "success"}

  return app


configure_logging(os.getenv("LOG_LEVEL", "INFO"))
app = create_app()


def main() -> None:
  import uvicorn

  uvicorn.run(
    "app.main:app",
    host=os.getenv("HOST", "127.0.0.1"),
    port=int(os.getenv("PORT", "8000")),
    access_log=False,
    log_config=None,
    timeout_graceful_shutdown=int(os.getenv("SHUTDOWN_GRACE_SECONDS", "10")),
  )

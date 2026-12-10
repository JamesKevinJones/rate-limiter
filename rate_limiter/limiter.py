from __future__ import annotations

import asyncio
import logging
import math
import time

from redis.exceptions import RedisError

from rate_limiter import metrics
from rate_limiter.backends.base import RateLimitBackend
from rate_limiter.config import RateLimitConfig
from rate_limiter.models import RateLimitResult
from rate_limiter.resilience import CircuitBreaker
from rate_limiter.tracing import tracer

logger = logging.getLogger(__name__)

# Errors that mean "the backend is unhealthy", not "the request is bad".
BACKEND_ERRORS: tuple[type[BaseException], ...] = (RedisError, OSError, TimeoutError)


class RateLimiter:
  """Applies the configured strategy through a backend, guarded by a circuit breaker.

  When the backend fails or the breaker is open, the decision comes from
  `config.failure_mode`: "open" allows the request, "closed" denies it. Either way
  the result is marked `degraded=True` so the caller can tell.
  """

  def __init__(
    self,
    backend: RateLimitBackend,
    config: RateLimitConfig | None = None,
    breaker: CircuitBreaker | None = None,
  ) -> None:
    self._backend = backend
    self._config = config or RateLimitConfig()
    self._breaker = breaker or CircuitBreaker(
      failure_rate=self._config.breaker_failure_rate,
      min_calls=self._config.breaker_min_calls,
      window_seconds=self._config.breaker_window_seconds,
      reset_seconds=self._config.breaker_reset_seconds,
      consecutive_failures=self._config.breaker_consecutive_failures,
    )
    self.fallback_count = 0

  @property
  def config(self) -> RateLimitConfig:
    return self._config

  @property
  def backend(self) -> RateLimitBackend:
    return self._backend

  @property
  def breaker(self) -> CircuitBreaker:
    return self._breaker

  def key_for(self, identifier: str) -> str:
    # Strategy is part of the key: the two strategies use different Redis types,
    # so toggling must not read a ZSET as a HASH (WRONGTYPE).
    return f"{self._config.key_prefix}:{self._config.strategy}:{identifier}"

  async def is_allowed(self, identifier: str, now_ms: int | None = None) -> RateLimitResult:
    strategy = self._config.strategy
    start = time.perf_counter()
    with tracer.start_as_current_span("rate_limit.check") as span:
      span.set_attribute("rate_limit.strategy", strategy)
      span.set_attribute("rate_limit.backend", self._backend.name)
      result = await self._decide(identifier, now_ms)
      span.set_attribute("rate_limit.allowed", result.allowed)
      span.set_attribute("rate_limit.degraded", result.degraded)
    metrics.CHECK_DURATION.labels(strategy).observe(time.perf_counter() - start)
    metrics.REQUESTS.labels("allowed" if result.allowed else "denied", strategy).inc()
    return result

  async def _decide(self, identifier: str, now_ms: int | None) -> RateLimitResult:
    if not self._breaker.allow_request():
      return self._fallback("breaker_open")

    try:
      result = await asyncio.wait_for(
        self._backend.check_rate_limit(
          key=self.key_for(identifier),
          max_requests=self._config.max_requests,
          window_seconds=self._config.window_seconds,
          now_ms=now_ms,
          strategy=self._config.strategy,
        ),
        timeout=self._config.backend_timeout_seconds,
      )
    # On a timeout the script may already have run in Redis, so the slot can be
    # spent even though this request gets the fallback answer (ADR-014, item 9).
    except BACKEND_ERRORS as exc:
      metrics.BACKEND_ERRORS.labels(type(exc).__name__).inc()
      self._breaker.record_failure()
      logger.warning(
        "rate limit backend error",
        extra={"fields": {"error": type(exc).__name__, "detail": str(exc)[:200]}},
      )
      return self._fallback("backend_error")

    self._breaker.record_success()
    return result

  def _fallback(self, reason: str) -> RateLimitResult:
    self.fallback_count += 1
    metrics.FALLBACK.labels(reason, self._config.failure_mode).inc()
    limit = self._config.max_requests
    if self._config.failure_mode == "open":
      return RateLimitResult(allowed=True, limit=limit, remaining=limit, retry_after=0, degraded=True)
    return RateLimitResult(
      allowed=False,
      limit=limit,
      remaining=0,
      retry_after=max(1, math.ceil(self._config.breaker_reset_seconds)),
      degraded=True,
    )

  async def ready(self) -> bool:
    try:
      return await asyncio.wait_for(self._backend.ping(), timeout=self._config.backend_timeout_seconds)
    except BACKEND_ERRORS:
      return False

  async def close(self) -> None:
    await self._backend.close()

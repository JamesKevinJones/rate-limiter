from __future__ import annotations

import time

from rate_limiter.backends.base import RateLimitBackend
from rate_limiter.config import RateLimitConfig
from rate_limiter.models import RateLimitResult


class SlidingWindowLimiter:
  def __init__(self, backend: RateLimitBackend, config: RateLimitConfig | None = None) -> None:
    self._backend = backend
    self._config = config or RateLimitConfig()

  @property
  def config(self) -> RateLimitConfig:
    return self._config

  async def is_allowed(self, identifier: str, now_ms: int | None = None) -> RateLimitResult:
    key = identifier
    if now_ms is None:
      now_ms = int(time.time() * 1000)

    return await self._backend.check_rate_limit(
      key=f"{self._config.key_prefix}:{key}",
      max_requests=self._config.max_requests,
      window_seconds=self._config.window_seconds,
      now_ms=now_ms,
    )

  async def close(self) -> None:
    await self._backend.close()

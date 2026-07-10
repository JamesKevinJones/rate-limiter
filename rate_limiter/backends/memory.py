from __future__ import annotations

import asyncio
import time
from collections import defaultdict, deque

from rate_limiter.backends.base import RateLimitBackend
from rate_limiter.models import RateLimitResult


class InMemoryBackend(RateLimitBackend):
  """Thread-safe in-memory sliding window log for local testing."""

  def __init__(self) -> None:
    self._windows: dict[str, deque[float]] = defaultdict(deque)
    self._locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)

  async def check_rate_limit(
    self,
    key: str,
    max_requests: int,
    window_seconds: int,
    now_ms: int | None = None,
  ) -> RateLimitResult:
    now = (now_ms / 1000.0) if now_ms is not None else time.time()
    window_start = now - window_seconds

    async with self._locks[key]:
      timestamps = self._windows[key]
      while timestamps and timestamps[0] <= window_start:
        timestamps.popleft()

      if len(timestamps) < max_requests:
        timestamps.append(now)
        return RateLimitResult(
          allowed=True,
          limit=max_requests,
          remaining=max_requests - len(timestamps),
          retry_after=0,
        )

      oldest = timestamps[0]
      retry_after = max(1, int((oldest + window_seconds) - now) + 1)
      return RateLimitResult(
        allowed=False,
        limit=max_requests,
        remaining=0,
        retry_after=retry_after,
      )

  async def close(self) -> None:
    self._windows.clear()
    self._locks.clear()

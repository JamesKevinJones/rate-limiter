from __future__ import annotations

import asyncio
import math
import time
from collections import defaultdict, deque

from rate_limiter.backends.base import RateLimitBackend
from rate_limiter.config import Strategy
from rate_limiter.models import RateLimitResult


class InMemoryBackend(RateLimitBackend):
  """Single-process backend (sliding-window log or token bucket) for local dev and tests.

  Not shared across workers: each process has its own counters.
  """

  name = "memory"

  def __init__(self) -> None:
    self._windows: dict[str, deque[float]] = defaultdict(deque)
    self._buckets: dict[str, tuple[float, float]] = {}
    self._locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)

  async def check_rate_limit(
    self,
    key: str,
    max_requests: int,
    window_seconds: int,
    now_ms: int | None = None,
    strategy: Strategy = "sliding_window",
  ) -> RateLimitResult:
    now = (now_ms / 1000.0) if now_ms is not None else time.time()
    async with self._locks[key]:
      if strategy == "token_bucket":
        return self._token_bucket(key, max_requests, window_seconds, now)
      return self._sliding_window(key, max_requests, window_seconds, now)

  def _sliding_window(self, key: str, max_requests: int, window_seconds: int, now: float) -> RateLimitResult:
    window_start = now - window_seconds
    timestamps = self._windows[key]
    while timestamps and timestamps[0] <= window_start:
      timestamps.popleft()

    if len(timestamps) < max_requests:
      timestamps.append(now)
      return RateLimitResult(True, max_requests, max_requests - len(timestamps), 0)

    retry_after = max(1, math.ceil(timestamps[0] + window_seconds - now))
    return RateLimitResult(False, max_requests, 0, retry_after)

  def _token_bucket(self, key: str, capacity: int, window_seconds: int, now: float) -> RateLimitResult:
    rate = capacity / window_seconds  # tokens per second
    tokens, last = self._buckets.get(key, (float(capacity), now))
    tokens = min(float(capacity), tokens + max(0.0, now - last) * rate)

    if tokens >= 1.0:
      tokens -= 1.0
      self._buckets[key] = (tokens, now)
      return RateLimitResult(True, capacity, math.floor(tokens), 0)

    self._buckets[key] = (tokens, now)
    retry_after = max(1, math.ceil((1.0 - tokens) / rate))
    return RateLimitResult(False, capacity, 0, retry_after)

  async def close(self) -> None:
    self._windows.clear()
    self._buckets.clear()
    self._locks.clear()

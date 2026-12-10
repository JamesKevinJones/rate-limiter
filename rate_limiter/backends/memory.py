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

  Every key records when its state stops mattering (window empty, bucket full
  again). Every `sweep_every` checks, keys past that point are dropped, so idle
  clients don't accumulate forever.
  """

  name = "memory"

  def __init__(self, sweep_every: int = 1000) -> None:
    self._windows: dict[str, deque[float]] = defaultdict(deque)
    self._buckets: dict[str, tuple[float, float]] = {}
    self._locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
    self._expires: dict[str, float] = {}
    self._sweep_every = sweep_every
    self._calls = 0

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
        result = self._token_bucket(key, max_requests, window_seconds, now)
      else:
        result = self._sliding_window(key, max_requests, window_seconds, now)
    self._calls += 1
    if self._calls % self._sweep_every == 0:
      self.sweep(now)
    return result

  def sweep(self, now: float | None = None) -> int:
    """Drop keys whose state has fully expired. Returns how many were dropped.

    Synchronous (no awaits), so no other coroutine runs mid-sweep. A lock that
    is held, or has waiters, is skipped: deleting it would let a second lock be
    created for the same key.
    """
    now = time.time() if now is None else now
    expired = [k for k, until in self._expires.items() if until <= now]
    dropped = 0
    for key in expired:
      lock = self._locks.get(key)
      if lock is not None and lock.locked():
        continue
      self._windows.pop(key, None)
      self._buckets.pop(key, None)
      self._locks.pop(key, None)
      del self._expires[key]
      dropped += 1
    return dropped

  def _sliding_window(self, key: str, max_requests: int, window_seconds: int, now: float) -> RateLimitResult:
    window_start = now - window_seconds
    timestamps = self._windows[key]
    while timestamps and timestamps[0] <= window_start:
      timestamps.popleft()

    if len(timestamps) < max_requests:
      timestamps.append(now)
      self._expires[key] = timestamps[-1] + window_seconds
      return RateLimitResult(True, max_requests, max_requests - len(timestamps), 0)

    self._expires[key] = timestamps[-1] + window_seconds
    retry_after = max(1, math.ceil(timestamps[0] + window_seconds - now))
    return RateLimitResult(False, max_requests, 0, retry_after)

  def _token_bucket(self, key: str, capacity: int, window_seconds: int, now: float) -> RateLimitResult:
    rate = capacity / window_seconds  # tokens per second
    tokens, last = self._buckets.get(key, (float(capacity), now))
    tokens = min(float(capacity), tokens + max(0.0, now - last) * rate)

    if tokens >= 1.0:
      tokens -= 1.0
      self._buckets[key] = (tokens, now)
      self._expires[key] = now + (capacity - tokens) / rate
      return RateLimitResult(True, capacity, math.floor(tokens), 0)

    self._buckets[key] = (tokens, now)
    self._expires[key] = now + (capacity - tokens) / rate
    retry_after = max(1, math.ceil((1.0 - tokens) / rate))
    return RateLimitResult(False, capacity, 0, retry_after)

  async def close(self) -> None:
    self._windows.clear()
    self._buckets.clear()
    self._locks.clear()
    self._expires.clear()

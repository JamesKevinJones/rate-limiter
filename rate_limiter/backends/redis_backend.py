from __future__ import annotations

import time
import uuid
from typing import TYPE_CHECKING, Any

from rate_limiter.backends.base import RateLimitBackend
from rate_limiter.models import RateLimitResult

if TYPE_CHECKING:
  from redis.asyncio import Redis

_SLIDING_WINDOW_SCRIPT = """
local key = KEYS[1]
local now = tonumber(ARGV[1])
local window_ms = tonumber(ARGV[2])
local limit = tonumber(ARGV[3])
local member = ARGV[4]

redis.call('ZREMRANGEBYSCORE', key, 0, now - window_ms)
local count = redis.call('ZCARD', key)

if count < limit then
  redis.call('ZADD', key, now, member)
  redis.call('PEXPIRE', key, window_ms)
  return {1, limit - count - 1, 0}
end

local oldest = redis.call('ZRANGE', key, 0, 0, 'WITHSCORES')
local oldest_ts = tonumber(oldest[2])
local retry_after_ms = oldest_ts + window_ms - now
local retry_after = math.ceil(retry_after_ms / 1000)
if retry_after < 1 then
  retry_after = 1
end
return {0, 0, retry_after}
"""


class RedisBackend(RateLimitBackend):
  """Redis-backed sliding window log using a sorted set and Lua for atomicity."""

  def __init__(self, redis: Any) -> None:
    self._redis = redis
    self._script = self._redis.register_script(_SLIDING_WINDOW_SCRIPT)

  async def check_rate_limit(
    self,
    key: str,
    max_requests: int,
    window_seconds: int,
    now_ms: int | None = None,
  ) -> RateLimitResult:
    now = now_ms if now_ms is not None else int(time.time() * 1000)
    window_ms = window_seconds * 1000
    member = f"{now}-{uuid.uuid4()}"

    allowed, remaining, retry_after = await self._script(
      keys=[key],
      args=[now, window_ms, max_requests, member],
    )

    return RateLimitResult(
      allowed=bool(allowed),
      limit=max_requests,
      remaining=int(remaining),
      retry_after=int(retry_after),
    )

  async def close(self) -> None:
    await self._redis.aclose()

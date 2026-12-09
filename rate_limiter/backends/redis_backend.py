from __future__ import annotations

import logging
import time
import uuid
from typing import Any

from redis.exceptions import NoScriptError

from rate_limiter import metrics
from rate_limiter.backends.base import RateLimitBackend
from rate_limiter.config import Strategy
from rate_limiter.models import RateLimitResult
from rate_limiter.scripts import SCRIPTS
from rate_limiter.tracing import tracer

logger = logging.getLogger(__name__)


class RedisBackend(RateLimitBackend):
  """Shared backend: every decision is one atomic Lua script via EVALSHA.

  Scripts are loaded with SCRIPT LOAD and cached by SHA. If Redis forgets them
  (restart, failover, SCRIPT FLUSH) the NOSCRIPT error triggers one reload + retry.
  """

  name = "redis"

  def __init__(self, redis: Any, use_server_time: bool = True) -> None:
    self._redis = redis
    self._use_server_time = use_server_time
    self._shas: dict[str, str] = {}
    self.script_reloads = 0

  async def _load(self, name: str) -> str:
    sha: str = await self._redis.script_load(SCRIPTS[name])
    if isinstance(sha, bytes):
      sha = sha.decode()
    self._shas[name] = sha
    return sha

  async def _eval(self, name: str, keys: list[str], args: list[Any]) -> Any:
    start = time.perf_counter()
    with tracer.start_as_current_span("redis.evalsha") as span:
      span.set_attribute("db.system", "redis")
      span.set_attribute("db.operation", "EVALSHA")
      span.set_attribute("rate_limit.script", name)
      try:
        sha = self._shas.get(name) or await self._load(name)
        try:
          return await self._redis.evalsha(sha, len(keys), *keys, *args)
        except NoScriptError:
          self.script_reloads += 1
          metrics.SCRIPT_RELOADS.inc()
          span.add_event("noscript_reload")
          logger.warning("lua script missing from redis, reloading", extra={"fields": {"script": name}})
          sha = await self._load(name)
          return await self._redis.evalsha(sha, len(keys), *keys, *args)
      finally:
        metrics.REDIS_LATENCY.labels(name).observe(time.perf_counter() - start)

  async def check_rate_limit(
    self,
    key: str,
    max_requests: int,
    window_seconds: int,
    now_ms: int | None = None,
    strategy: Strategy = "sliding_window",
  ) -> RateLimitResult:
    if now_ms is None:
      now_ms = -1 if self._use_server_time else int(time.time() * 1000)
    window_ms = window_seconds * 1000

    if strategy == "token_bucket":
      reply = await self._eval("token_bucket", [key], [now_ms, max_requests, window_ms])
    else:
      member = uuid.uuid4().hex
      reply = await self._eval("sliding_window", [key], [now_ms, window_ms, max_requests, member])

    allowed, remaining, retry_after = reply
    return RateLimitResult(
      allowed=bool(int(allowed)),
      limit=max_requests,
      remaining=int(remaining),
      retry_after=int(retry_after),
    )

  async def ping(self) -> bool:
    return bool(await self._redis.ping())

  async def close(self) -> None:
    await self._redis.aclose()

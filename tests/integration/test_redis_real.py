"""Integration tests against a real Redis 7.4 container (no fakes).

The multi-process tests start separate OS processes, each with its own
connection pool and event loop, all hitting one key at once. That is the
situation a read-then-write limiter gets wrong and an atomic script gets right.
"""

import asyncio
import multiprocessing as mp
import uuid

import pytest
from redis.asyncio import Redis

from rate_limiter.backends.redis_backend import RedisBackend
from rate_limiter.config import RateLimitConfig
from rate_limiter.limiter import RateLimiter

pytestmark = pytest.mark.integration

WORKERS = 8
REQUESTS_PER_WORKER = 50


def _worker(redis_url: str, strategy: str, identifier: str, limit: int, barrier: object, out: object) -> None:
  async def run() -> list[bool]:
    redis = Redis.from_url(redis_url)
    limiter = RateLimiter(
      RedisBackend(redis),
      RateLimitConfig(
        max_requests=limit,
        window_seconds=3600,  # no refill/expiry during the test
        strategy=strategy,  # type: ignore[arg-type]
        backend_timeout_seconds=5,
      ),
    )
    await limiter.backend.ping()  # warm the pool before the start line
    barrier.wait()  # type: ignore[attr-defined]
    results = await asyncio.gather(*[limiter.is_allowed(identifier) for _ in range(REQUESTS_PER_WORKER)])
    await limiter.close()
    assert not any(r.degraded for r in results), "fell back instead of reaching Redis"
    return [r.allowed for r in results]

  out.put(asyncio.run(run()))  # type: ignore[attr-defined]


@pytest.mark.parametrize("strategy", ["sliding_window", "token_bucket"])
def test_many_processes_one_key_admit_exactly_the_limit(redis_url: str, strategy: str) -> None:
  ctx = mp.get_context("spawn")
  limit = 100
  identifier = f"contended-{uuid.uuid4().hex}"
  barrier = ctx.Barrier(WORKERS)
  out = ctx.Queue()
  procs = [
    ctx.Process(target=_worker, args=(redis_url, strategy, identifier, limit, barrier, out))
    for _ in range(WORKERS)
  ]
  for p in procs:
    p.start()
  results = [out.get(timeout=60) for _ in procs]
  for p in procs:
    p.join(timeout=30)
    assert p.exitcode == 0

  total = WORKERS * REQUESTS_PER_WORKER
  allowed = sum(sum(r) for r in results)
  # 400 concurrent requests from 8 processes, limit 100: exactly 100 get through.
  assert allowed == limit, f"{strategy}: {allowed} allowed out of {total}, limit {limit}"


async def test_noscript_after_flush_on_real_redis(redis_url: str) -> None:
  redis = Redis.from_url(redis_url)
  backend = RedisBackend(redis)
  limiter = RateLimiter(backend, RateLimitConfig(max_requests=5, window_seconds=60))
  ident = uuid.uuid4().hex
  assert (await limiter.is_allowed(ident)).allowed
  await redis.script_flush()
  second = await limiter.is_allowed(ident)
  assert second.allowed and not second.degraded
  assert second.remaining == 3
  assert backend.script_reloads == 1
  await limiter.close()


async def test_keys_expire_so_redis_does_not_grow(redis_url: str) -> None:
  redis = Redis.from_url(redis_url)
  for strategy in ("sliding_window", "token_bucket"):
    limiter = RateLimiter(
      RedisBackend(redis),
      RateLimitConfig(max_requests=5, window_seconds=7, strategy=strategy),  # type: ignore[arg-type]
    )
    ident = uuid.uuid4().hex
    await limiter.is_allowed(ident)
    ttl_ms = await redis.pttl(limiter.key_for(ident))
    assert 0 < ttl_ms <= 8_000, f"{strategy} ttl {ttl_ms}"
  await redis.aclose()


@pytest.mark.parametrize(("mode", "allowed"), [("open", True), ("closed", False)])
async def test_unreachable_redis_uses_failure_mode(mode: str, allowed: bool) -> None:
  # A port nothing listens on: real connection refused, not a mock.
  redis = Redis.from_url("redis://127.0.0.1:1/0", socket_connect_timeout=0.2)
  limiter = RateLimiter(
    RedisBackend(redis),
    RateLimitConfig(failure_mode=mode, backend_timeout_seconds=0.5),  # type: ignore[arg-type]
  )
  result = await limiter.is_allowed("anyone")
  assert result.degraded is True
  assert result.allowed is allowed
  assert await limiter.ready() is False
  await limiter.close()


async def test_app_redis_backend_survives_more_concurrency_than_pool_size(redis_url: str) -> None:
  # Regression for the k6 failure: one replica with ~250 requests in flight.
  # redis-py's default asyncio pool raises MaxConnectionsError past 100 checked-out
  # connections instead of waiting, which tripped the breaker into fail-open.
  from app.main import create_app

  app = create_app(max_requests=100, window_seconds=60, use_redis=True, redis_url=redis_url)
  limiter = app.state.limiter
  ident = f"pool-{uuid.uuid4().hex}"
  results = await asyncio.gather(*[limiter.is_allowed(ident) for _ in range(300)])
  await limiter.close()

  degraded = sum(r.degraded for r in results)
  assert degraded == 0, f"{degraded} of 300 fell back instead of reaching Redis"
  assert sum(r.allowed for r in results) == 100

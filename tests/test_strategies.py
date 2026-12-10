"""Both strategies against both backends. fakeredis runs the real Lua scripts
(via lupa); real-Redis integration tests live in tests/integration."""

import asyncio

import fakeredis
import pytest

from rate_limiter.backends.base import RateLimitBackend
from rate_limiter.backends.memory import InMemoryBackend
from rate_limiter.backends.redis_backend import RedisBackend
from rate_limiter.config import RateLimitConfig
from rate_limiter.limiter import RateLimiter

T0 = 1_700_000_000_000


@pytest.fixture(params=["memory", "redis"])
def backend(request: pytest.FixtureRequest) -> RateLimitBackend:
  if request.param == "memory":
    return InMemoryBackend()
  return RedisBackend(fakeredis.FakeAsyncRedis())


def make(backend: RateLimitBackend, strategy: str, limit: int = 5, window: int = 10) -> RateLimiter:
  return RateLimiter(
    backend,
    RateLimitConfig(max_requests=limit, window_seconds=window, strategy=strategy),  # type: ignore[arg-type]
  )


async def test_sliding_window_allows_limit_then_denies(backend: RateLimitBackend) -> None:
  limiter = make(backend, "sliding_window")
  results = [await limiter.is_allowed("a", now_ms=T0 + i) for i in range(6)]
  assert [r.allowed for r in results] == [True] * 5 + [False]
  assert [r.remaining for r in results[:5]] == [4, 3, 2, 1, 0]
  assert results[5].retry_after == 10


async def test_sliding_window_frees_slot_after_window(backend: RateLimitBackend) -> None:
  limiter = make(backend, "sliding_window")
  for i in range(5):
    await limiter.is_allowed("a", now_ms=T0 + i * 1000)
  assert (await limiter.is_allowed("a", now_ms=T0 + 9_999)).allowed is False
  # The first request (at T0) leaves the 10s window at T0 + 10_000.
  assert (await limiter.is_allowed("a", now_ms=T0 + 10_000)).allowed is True
  assert (await limiter.is_allowed("a", now_ms=T0 + 10_001)).allowed is False


async def test_token_bucket_burst_then_refill(backend: RateLimitBackend) -> None:
  limiter = make(backend, "token_bucket", limit=5, window=10)  # refills 1 token / 2s
  burst = [await limiter.is_allowed("a", now_ms=T0) for _ in range(6)]
  assert [r.allowed for r in burst] == [True] * 5 + [False]
  assert burst[5].retry_after == 2

  assert (await limiter.is_allowed("a", now_ms=T0 + 1_999)).allowed is False
  refilled = await limiter.is_allowed("a", now_ms=T0 + 2_000 + 1)
  assert refilled.allowed is True
  assert refilled.remaining == 0


async def test_token_bucket_caps_at_capacity(backend: RateLimitBackend) -> None:
  limiter = make(backend, "token_bucket", limit=3, window=3)
  await limiter.is_allowed("a", now_ms=T0)
  # An hour idle must not bank more than `capacity` tokens.
  later = T0 + 3_600_000
  results = [await limiter.is_allowed("a", now_ms=later) for _ in range(4)]
  assert [r.allowed for r in results] == [True, True, True, False]


async def test_strategies_use_separate_keys(backend: RateLimitBackend) -> None:
  # Toggling strategy on a live Redis must not hit WRONGTYPE on an old key.
  sw = make(backend, "sliding_window", limit=1)
  tb = make(backend, "token_bucket", limit=1)
  assert (await sw.is_allowed("a", now_ms=T0)).allowed is True
  assert (await tb.is_allowed("a", now_ms=T0)).allowed is True
  assert tb.fallback_count == 0


@pytest.mark.parametrize("strategy", ["sliding_window", "token_bucket"])
async def test_concurrent_same_key_never_over_admits(backend: RateLimitBackend, strategy: str) -> None:
  limiter = make(backend, strategy, limit=10, window=60)
  results = await asyncio.gather(*[limiter.is_allowed("hot", now_ms=T0) for _ in range(50)])
  assert sum(r.allowed for r in results) == 10


async def test_redis_reloads_script_after_flush() -> None:
  redis = fakeredis.FakeAsyncRedis()
  backend = RedisBackend(redis)
  limiter = make(backend, "sliding_window")
  assert (await limiter.is_allowed("a", now_ms=T0)).allowed is True

  await redis.script_flush()  # simulates a Redis restart / failover
  result = await limiter.is_allowed("a", now_ms=T0 + 1)
  assert result.allowed is True
  assert result.remaining == 3
  assert backend.script_reloads == 1


async def test_redis_server_time_mode() -> None:
  # now_ms omitted -> script reads Redis TIME instead of the worker clock.
  limiter = make(RedisBackend(fakeredis.FakeAsyncRedis()), "sliding_window", limit=2)
  results = [await limiter.is_allowed("a") for _ in range(3)]
  assert [r.allowed for r in results] == [True, True, False]

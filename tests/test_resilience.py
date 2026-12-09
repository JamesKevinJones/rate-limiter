import asyncio

import pytest
from httpx import ASGITransport, AsyncClient
from redis.exceptions import ConnectionError as RedisConnectionError

from app.main import create_app
from rate_limiter.backends.base import RateLimitBackend
from rate_limiter.backends.memory import InMemoryBackend
from rate_limiter.config import RateLimitConfig, Strategy
from rate_limiter.limiter import RateLimiter
from rate_limiter.models import RateLimitResult
from rate_limiter.resilience import CircuitBreaker


class FakeClock:
  def __init__(self) -> None:
    self.now = 0.0

  def __call__(self) -> float:
    return self.now


class FlakyBackend(RateLimitBackend):
  """Real in-memory decisions, but can be switched to fail like a dead Redis."""

  name = "flaky"

  def __init__(self) -> None:
    self.inner = InMemoryBackend()
    self.down = False
    self.hang = False
    self.calls = 0

  async def check_rate_limit(
    self,
    key: str,
    max_requests: int,
    window_seconds: int,
    now_ms: int | None = None,
    strategy: Strategy = "sliding_window",
  ) -> RateLimitResult:
    self.calls += 1
    if self.hang:
      await asyncio.sleep(10)
    if self.down:
      raise RedisConnectionError("Connection refused")
    return await self.inner.check_rate_limit(key, max_requests, window_seconds, now_ms, strategy)

  async def ping(self) -> bool:
    if self.down:
      raise RedisConnectionError("Connection refused")
    return True

  async def close(self) -> None:
    pass


# --- CircuitBreaker state machine -------------------------------------------


def test_breaker_opens_after_threshold_and_half_opens_after_reset() -> None:
  clock = FakeClock()
  breaker = CircuitBreaker(failure_threshold=3, reset_seconds=5, clock=clock)
  for _ in range(2):
    breaker.record_failure()
  assert breaker.state == "closed"
  breaker.record_failure()
  assert breaker.state == "open"
  assert breaker.allow_request() is False

  clock.now = 5.0
  assert breaker.allow_request() is True  # the single trial
  assert breaker.state == "half_open"
  assert breaker.allow_request() is False  # second caller waits for the trial


def test_breaker_trial_success_closes_and_failure_reopens() -> None:
  clock = FakeClock()
  breaker = CircuitBreaker(failure_threshold=1, reset_seconds=5, clock=clock)
  breaker.record_failure()
  clock.now = 5.0
  assert breaker.allow_request() is True
  breaker.record_failure()
  assert breaker.state == "open"
  assert breaker.allow_request() is False

  clock.now = 10.0
  assert breaker.allow_request() is True
  breaker.record_success()
  assert breaker.state == "closed"
  assert breaker.allow_request() is True


def test_breaker_abandoned_trial_does_not_wedge() -> None:
  clock = FakeClock()
  breaker = CircuitBreaker(failure_threshold=1, reset_seconds=5, clock=clock)
  breaker.record_failure()
  clock.now = 5.0
  assert breaker.allow_request() is True  # trial starts, never reports (cancelled)
  clock.now = 10.0
  assert breaker.allow_request() is True


def test_success_resets_consecutive_failure_count() -> None:
  breaker = CircuitBreaker(failure_threshold=2, reset_seconds=5, clock=FakeClock())
  breaker.record_failure()
  breaker.record_success()
  breaker.record_failure()
  assert breaker.state == "closed"


# --- Limiter fallback modes --------------------------------------------------


def limiter_with(backend: FlakyBackend, mode: str, clock: FakeClock | None = None) -> RateLimiter:
  config = RateLimitConfig(
    max_requests=2,
    window_seconds=60,
    failure_mode=mode,  # type: ignore[arg-type]
    backend_timeout_seconds=0.05,
    breaker_failure_threshold=2,
    breaker_reset_seconds=5,
  )
  breaker = CircuitBreaker(2, 5, clock=clock or FakeClock())
  return RateLimiter(backend, config, breaker)


async def test_fail_open_allows_and_marks_degraded() -> None:
  backend = FlakyBackend()
  backend.down = True
  limiter = limiter_with(backend, "open")
  results = [await limiter.is_allowed("a") for _ in range(5)]
  assert all(r.allowed and r.degraded for r in results)
  assert limiter.fallback_count == 5


async def test_fail_closed_denies_with_retry_after() -> None:
  backend = FlakyBackend()
  backend.down = True
  limiter = limiter_with(backend, "closed")
  result = await limiter.is_allowed("a")
  assert result.allowed is False
  assert result.degraded is True
  assert result.retry_after == 5


async def test_open_breaker_stops_calling_backend() -> None:
  backend = FlakyBackend()
  backend.down = True
  limiter = limiter_with(backend, "open")
  for _ in range(10):
    await limiter.is_allowed("a")
  assert backend.calls == 2  # threshold reached, then the breaker short-circuits
  assert limiter.breaker.state == "open"


async def test_timeout_counts_as_failure() -> None:
  backend = FlakyBackend()
  backend.hang = True
  limiter = limiter_with(backend, "closed")
  result = await asyncio.wait_for(limiter.is_allowed("a"), timeout=1)
  assert result.degraded is True
  assert result.allowed is False


async def test_recovers_after_backend_returns() -> None:
  clock = FakeClock()
  backend = FlakyBackend()
  backend.down = True
  limiter = limiter_with(backend, "closed", clock)
  for _ in range(2):
    await limiter.is_allowed("a")
  assert limiter.breaker.state == "open"

  backend.down = False
  clock.now = 5.0
  result = await limiter.is_allowed("a")
  assert result.allowed is True
  assert result.degraded is False
  assert limiter.breaker.state == "closed"


# --- HTTP surface ------------------------------------------------------------


@pytest.mark.parametrize(
  ("mode", "status", "header"),
  [("open", 200, "fail-open"), ("closed", 503, "fail-closed")],
)
async def test_http_degraded_responses(mode: str, status: int, header: str) -> None:
  backend = FlakyBackend()
  backend.down = True
  app = create_app(max_requests=2, window_seconds=60, failure_mode=mode, backend=backend)
  async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
    response = await client.get("/api/resource")
  assert response.status_code == status
  assert response.headers["x-ratelimit-degraded"] == header
  assert "x-ratelimit-remaining" not in response.headers
  if status == 503:
    assert response.headers["content-type"] == "application/problem+json"
    assert response.json()["status"] == 503


async def test_readyz_reflects_backend() -> None:
  backend = FlakyBackend()
  app = create_app(backend=backend)
  async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
    assert (await client.get("/readyz")).status_code == 200
    backend.down = True
    not_ready = await client.get("/readyz")
    assert not_ready.status_code == 503
    assert not_ready.headers["content-type"] == "application/problem+json"
    # Liveness never depends on the backend.
    assert (await client.get("/healthz")).status_code == 200

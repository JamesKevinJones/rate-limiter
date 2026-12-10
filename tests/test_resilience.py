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
# Failure-rate policy (ADR-004): open when at least `failure_rate` of the calls
# in the last `window_seconds` failed, once at least `min_calls` were made.


def breaker_at(clock: FakeClock, **kw: float) -> CircuitBreaker:
  args = {"failure_rate": 0.5, "min_calls": 20, "window_seconds": 10, "reset_seconds": 5}
  args.update(kw)
  return CircuitBreaker(clock=clock, **args)  # type: ignore[arg-type]


def test_correlated_timeout_burst_in_a_busy_window_does_not_open() -> None:
  # The CI failure: one ~250 ms stall times out every in-flight call at once.
  clock = FakeClock()
  breaker = breaker_at(clock)
  for _ in range(2000):
    breaker.record_success()
  for _ in range(64):
    breaker.record_failure()
  assert breaker.state == "closed"


def test_outage_opens_as_soon_as_min_calls_fail() -> None:
  clock = FakeClock()
  breaker = breaker_at(clock, consecutive_failures=0)  # rate rule alone
  for _ in range(19):
    breaker.record_failure()
  assert breaker.state == "closed"  # too few calls to judge
  breaker.record_failure()
  assert breaker.state == "open"
  assert breaker.allow_request() is False


def test_failure_rate_threshold_is_inclusive_and_respected() -> None:
  clock = FakeClock()
  breaker = breaker_at(clock, consecutive_failures=0)  # rate rule alone
  for _ in range(11):
    breaker.record_success()
  for _ in range(10):
    breaker.record_failure()
  assert breaker.state == "closed"  # 10/21 < 50%
  breaker.record_failure()
  assert breaker.state == "open"  # 11/22 = 50%


def test_old_calls_leave_the_window() -> None:
  clock = FakeClock()
  breaker = breaker_at(clock)
  for _ in range(1000):
    breaker.record_success()
  clock.now = 11.0  # the successes are now outside the 10 s window
  for _ in range(20):
    breaker.record_failure()
  assert breaker.state == "open"


def test_open_half_opens_after_reset_with_a_single_trial() -> None:
  clock = FakeClock()
  breaker = breaker_at(clock, min_calls=1)
  breaker.record_failure()
  assert breaker.state == "open"
  clock.now = 4.9
  assert breaker.allow_request() is False
  clock.now = 5.0
  assert breaker.allow_request() is True  # the single trial
  assert breaker.state == "half_open"
  assert breaker.allow_request() is False  # second caller waits for the trial


def test_trial_success_closes_with_a_clean_window() -> None:
  clock = FakeClock()
  breaker = breaker_at(clock, min_calls=1)
  breaker.record_failure()
  clock.now = 5.0
  assert breaker.allow_request() is True
  breaker.record_success()
  assert breaker.state == "closed"
  # Pre-outage failures must not reopen it on the next single failure.
  breaker.record_success()
  breaker.record_failure()
  breaker.record_success()
  assert breaker.state == "closed"


def test_trial_failure_reopens() -> None:
  clock = FakeClock()
  breaker = breaker_at(clock, min_calls=1)
  breaker.record_failure()
  clock.now = 5.0
  assert breaker.allow_request() is True
  breaker.record_failure()
  assert breaker.state == "open"
  assert breaker.allow_request() is False


def test_breaker_abandoned_trial_does_not_wedge() -> None:
  clock = FakeClock()
  breaker = breaker_at(clock, min_calls=1)
  breaker.record_failure()
  clock.now = 5.0
  assert breaker.allow_request() is True  # trial starts, never reports (cancelled)
  clock.now = 10.0
  assert breaker.allow_request() is True


def test_late_success_does_not_close_an_open_breaker() -> None:
  # A request that started before the breaker opened can still succeed after it.
  # That proves nothing about the backend now; only a half-open trial may close it.
  clock = FakeClock()
  breaker = breaker_at(clock, min_calls=1)
  breaker.record_failure()
  assert breaker.state == "open"
  breaker.record_success()
  assert breaker.state == "open"
  assert breaker.allow_request() is False


def test_low_traffic_outage_opens_on_consecutive_failures() -> None:
  # Below min_calls the rate rule never fires, so a dead Redis at 1 req/s would
  # cost every request the full backend timeout. A short consecutive run opens it.
  clock = FakeClock()
  breaker = breaker_at(clock, consecutive_failures=5)
  for i in range(4):
    clock.now = float(i)
    breaker.record_failure()
  assert breaker.state == "closed"
  breaker.record_failure()
  assert breaker.state == "open"


def test_success_resets_the_consecutive_count() -> None:
  clock = FakeClock()
  breaker = breaker_at(clock, consecutive_failures=5)
  for _ in range(4):
    breaker.record_failure()
  breaker.record_success()
  for _ in range(4):
    breaker.record_failure()
  assert breaker.state == "closed"


def test_consecutive_rule_is_off_once_the_window_is_busy() -> None:
  # At volume the rate rule decides alone: a correlated timeout burst is not an outage.
  clock = FakeClock()
  breaker = breaker_at(clock, consecutive_failures=5)
  for _ in range(100):
    breaker.record_success()
  for _ in range(30):
    breaker.record_failure()
  assert breaker.state == "closed"


def test_invalid_parameters_are_rejected() -> None:
  import pytest

  for bad in ({"failure_rate": 0}, {"failure_rate": 1.5}, {"min_calls": 0}, {"window_seconds": 0}):
    with pytest.raises(ValueError):
      breaker_at(FakeClock(), **bad)


# --- Limiter fallback modes --------------------------------------------------


def limiter_with(backend: FlakyBackend, mode: str, clock: FakeClock | None = None) -> RateLimiter:
  config = RateLimitConfig(
    max_requests=2,
    window_seconds=60,
    failure_mode=mode,  # type: ignore[arg-type]
    backend_timeout_seconds=0.05,
    breaker_min_calls=2,
    breaker_reset_seconds=5,
  )
  breaker = CircuitBreaker(failure_rate=0.5, min_calls=2, reset_seconds=5, clock=clock or FakeClock())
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


def test_consecutive_failures_flows_from_env_to_the_breaker(monkeypatch) -> None:  # type: ignore[no-untyped-def]
  monkeypatch.setenv("RATE_LIMIT_BREAKER_CONSECUTIVE_FAILURES", "3")
  app = create_app(use_redis=False)
  assert app.state.limiter.breaker.consecutive_failures == 3

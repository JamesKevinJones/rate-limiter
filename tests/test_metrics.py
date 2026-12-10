import json
import logging
import re

import fakeredis
import pytest
from httpx import ASGITransport, AsyncClient
from prometheus_client import REGISTRY

from app.main import create_app
from rate_limiter.backends.redis_backend import RedisBackend
from rate_limiter.observability import JsonFormatter
from tests.test_resilience import FlakyBackend


def sample(name: str, **labels: str) -> float:
  return REGISTRY.get_sample_value(name, labels) or 0.0


async def test_decision_and_latency_metrics_from_real_lua() -> None:
  backend = RedisBackend(fakeredis.FakeAsyncRedis())
  app = create_app(max_requests=2, window_seconds=60, strategy="token_bucket", backend=backend)
  before_allowed = sample("rate_limit_requests_total", decision="allowed", strategy="token_bucket")
  before_denied = sample("rate_limit_requests_total", decision="denied", strategy="token_bucket")
  before_evals = sample("rate_limit_redis_latency_seconds_count", strategy="token_bucket")

  async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
    codes = [(await client.get("/api/resource", headers={"X-API-Key": "m1"})).status_code for _ in range(3)]

  assert codes == [200, 200, 429]
  assert (
    sample("rate_limit_requests_total", decision="allowed", strategy="token_bucket") - before_allowed == 2
  )
  assert sample("rate_limit_requests_total", decision="denied", strategy="token_bucket") - before_denied == 1
  assert sample("rate_limit_redis_latency_seconds_count", strategy="token_bucket") - before_evals == 3


@pytest.mark.parametrize("mode", ["open", "closed"])
async def test_fallback_metric_and_breaker_gauge(mode: str) -> None:
  backend = FlakyBackend()
  backend.down = True
  app = create_app(failure_mode=mode, backend=backend)
  before = sample("rate_limit_fallback_total", reason="backend_error", mode=mode)
  async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
    for _ in range(25):
      await client.get("/api/resource")
  # Default policy below 20 calls: 5 failures in a row open it, then it short-circuits.
  assert sample("rate_limit_fallback_total", reason="backend_error", mode=mode) - before == 5
  assert sample("rate_limit_circuit_state") == 2


async def test_metrics_endpoint_is_off_by_default() -> None:
  app = create_app(use_redis=False)
  async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
    assert (await client.get("/metrics")).status_code == 404


async def test_metrics_enabled_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setenv("METRICS_ENABLED", "true")
  app = create_app(use_redis=False)
  async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
    response = await client.get("/metrics")
  assert response.status_code == 200
  assert "rate_limit_requests_total" in response.text


async def test_metrics_endpoint_exposes_red_and_limiter_series() -> None:
  app = create_app(max_requests=5, use_redis=False, metrics_enabled=True)
  async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
    await client.get("/api/resource")
    response = await client.get("/metrics")
    for _ in range(20):  # /metrics itself is never rate limited
      assert (await client.get("/metrics")).status_code == 200
  body = response.text
  assert response.headers["content-type"].startswith("text/plain")
  for name in (
    "rate_limit_requests_total",
    "rate_limit_check_duration_seconds_bucket",
    "rate_limit_fallback_total",
    "http_requests_total",
    "http_request_duration_seconds_bucket",
  ):
    assert name in body
  assert 'route="/api/resource"' in body


async def test_logs_carry_trace_id_inside_a_request(caplog: pytest.LogCaptureFixture) -> None:
  caplog.set_level(logging.INFO, logger="rate_limiter.access")
  app = create_app(use_redis=False)
  async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
    await client.get("/api/resource")
  record = next(r for r in caplog.records if r.name == "rate_limiter.access")
  line = json.loads(JsonFormatter().format(record))
  # The OTel server span wraps RequestContextMiddleware, so the access line
  # is emitted inside it and carries its trace ID.
  assert re.fullmatch(r"[0-9a-f]{32}", line["trace_id"])
  assert line["trace_id"] != "0" * 32


async def test_breaker_opens_and_backend_error_types_are_counted() -> None:
  backend = FlakyBackend()
  backend.down = True
  app = create_app(failure_mode="open", backend=backend)
  opens_before = sample("rate_limit_circuit_opens_total")
  errors_before = sample("rate_limit_backend_errors_total", error="ConnectionError")
  async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
    for _ in range(25):
      await client.get("/api/resource")
  # Five ConnectionErrors (redis' subclass name) in a row open the breaker exactly once.
  assert sample("rate_limit_circuit_opens_total") - opens_before == 1
  assert sample("rate_limit_backend_errors_total", error="ConnectionError") - errors_before == 5

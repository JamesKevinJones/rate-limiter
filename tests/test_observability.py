import asyncio
import json
import logging

import pytest
from httpx import ASGITransport, AsyncClient
from prometheus_client import REGISTRY

from app.main import create_app
from rate_limiter.observability import JsonFormatter


@pytest.fixture
async def client() -> AsyncClient:
  app = create_app(max_requests=1, window_seconds=60, use_redis=False)
  async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http_client:
    yield http_client


async def test_generates_request_id(client: AsyncClient) -> None:
  response = await client.get("/healthz")
  rid = response.headers["x-request-id"]
  assert len(rid) == 32
  assert rid != (await client.get("/healthz")).headers["x-request-id"]


async def test_echoes_valid_incoming_request_id(client: AsyncClient) -> None:
  response = await client.get("/healthz", headers={"X-Request-ID": "trace-abc.123"})
  assert response.headers["x-request-id"] == "trace-abc.123"


async def test_rejects_unsafe_incoming_request_id(client: AsyncClient) -> None:
  response = await client.get("/healthz", headers={"X-Request-ID": 'evil"} {"level":"x'})
  assert response.headers["x-request-id"] != 'evil"} {"level":"x'
  assert len(response.headers["x-request-id"]) == 32


async def test_429_also_carries_request_id(client: AsyncClient) -> None:
  await client.get("/api/resource")
  blocked = await client.get("/api/resource", headers={"X-Request-ID": "r-429"})
  assert blocked.status_code == 429
  assert blocked.headers["x-request-id"] == "r-429"


async def test_access_log_is_json_with_request_id(
  client: AsyncClient, caplog: pytest.LogCaptureFixture
) -> None:
  caplog.set_level(logging.INFO, logger="rate_limiter.access")
  await client.get("/api/resource", headers={"X-Request-ID": "log-me"})
  record = next(r for r in caplog.records if r.name == "rate_limiter.access")

  line = json.loads(JsonFormatter().format(record))
  assert line["msg"] == "request"
  assert line["request_id"] == "log-me"
  assert line["status"] == 200
  assert line["path"] == "/api/resource"
  assert isinstance(line["duration_ms"], float)


def http_requests(route: str, status: str) -> float:
  labels = {"method": "GET", "route": route, "status": status}
  return REGISTRY.get_sample_value("http_requests_total", labels) or 0.0


async def test_429_is_counted_under_its_route_not_unmatched(client: AsyncClient) -> None:
  before = http_requests("/api/resource", "429")
  await client.get("/api/resource")
  assert (await client.get("/api/resource")).status_code == 429
  assert http_requests("/api/resource", "429") - before == 1


async def test_unknown_path_is_still_unmatched(client: AsyncClient) -> None:
  before = http_requests("unmatched", "404")
  assert (await client.get("/no/such/thing/42")).status_code == 404
  assert http_requests("unmatched", "404") - before == 1


async def test_shed_503_gets_request_id_metric_and_access_log(caplog: pytest.LogCaptureFixture) -> None:
  caplog.set_level(logging.INFO, logger="rate_limiter.access")
  gate = asyncio.Event()
  app = create_app(max_requests=1000, use_redis=False, max_in_flight=1)

  @app.get("/slow")
  async def slow() -> dict[str, str]:
    await gate.wait()
    return {"ok": "yes"}

  before = http_requests("/api/resource", "503")
  async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http_client:
    held = asyncio.create_task(http_client.get("/slow"))
    await asyncio.sleep(0.05)
    shed = await http_client.get("/api/resource", headers={"X-Request-ID": "shed-1"})
    gate.set()
    await held

  assert shed.status_code == 503
  assert shed.headers["x-request-id"] == "shed-1"
  assert http_requests("/api/resource", "503") - before == 1
  lines = [json.loads(JsonFormatter().format(r)) for r in caplog.records if r.name == "rate_limiter.access"]
  assert any(line["request_id"] == "shed-1" and line["status"] == 503 for line in lines)


async def test_unhandled_error_is_a_500_problem_with_request_id() -> None:
  app = create_app(use_redis=False)

  @app.get("/boom")
  async def boom() -> None:
    raise RuntimeError("kaboom")

  transport = ASGITransport(app=app, raise_app_exceptions=False)
  async with AsyncClient(transport=transport, base_url="http://test") as http_client:
    response = await http_client.get("/boom", headers={"X-Request-ID": "err-1"})

  assert response.status_code == 500
  assert response.headers["x-request-id"] == "err-1"
  assert response.headers["content-type"] == "application/problem+json"
  assert "kaboom" not in response.text  # no internals leak to the client

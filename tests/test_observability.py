import json
import logging

import pytest
from httpx import ASGITransport, AsyncClient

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

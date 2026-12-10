import asyncio

import pytest
from httpx import ASGITransport, AsyncClient

from app.main import create_app
from rate_limiter.algorithms.sliding_window import SlidingWindowLimiter
from rate_limiter.backends.memory import InMemoryBackend
from rate_limiter.config import RateLimitConfig


@pytest.fixture
def limiter() -> SlidingWindowLimiter:
  return SlidingWindowLimiter(
    InMemoryBackend(),
    RateLimitConfig(max_requests=5, window_seconds=60),
  )


@pytest.mark.asyncio
async def test_allows_requests_under_limit(limiter: SlidingWindowLimiter) -> None:
  base_time = 1_700_000_000_000

  for index in range(5):
    result = await limiter.is_allowed("client-a", now_ms=base_time + index)
    assert result.allowed is True
    assert result.remaining == 4 - index


@pytest.mark.asyncio
async def test_blocks_request_over_limit(limiter: SlidingWindowLimiter) -> None:
  base_time = 1_700_000_000_000

  for index in range(5):
    await limiter.is_allowed("client-a", now_ms=base_time + index)

  blocked = await limiter.is_allowed("client-a", now_ms=base_time + 5)
  assert blocked.allowed is False
  assert blocked.remaining == 0
  assert blocked.retry_after >= 1


@pytest.mark.asyncio
async def test_sliding_window_expires_old_requests(limiter: SlidingWindowLimiter) -> None:
  base_time = 1_700_000_000_000
  window_ms = limiter.config.window_seconds * 1000

  for index in range(5):
    await limiter.is_allowed("client-a", now_ms=base_time + index)

  blocked = await limiter.is_allowed("client-a", now_ms=base_time + 5)
  assert blocked.allowed is False

  after_window = await limiter.is_allowed("client-a", now_ms=base_time + window_ms + 1)
  assert after_window.allowed is True


@pytest.mark.asyncio
async def test_identifiers_are_isolated(limiter: SlidingWindowLimiter) -> None:
  base_time = 1_700_000_000_000

  for index in range(5):
    await limiter.is_allowed("client-a", now_ms=base_time + index)

  other_client = await limiter.is_allowed("client-b", now_ms=base_time + 5)
  assert other_client.allowed is True


@pytest.mark.asyncio
async def test_concurrent_requests_respect_limit() -> None:
  limiter = SlidingWindowLimiter(
    InMemoryBackend(),
    RateLimitConfig(max_requests=10, window_seconds=60),
  )
  base_time = 1_700_000_000_000

  results = await asyncio.gather(
    *[limiter.is_allowed("concurrent-client", now_ms=base_time) for _ in range(25)]
  )

  allowed_count = sum(1 for result in results if result.allowed)
  denied_count = sum(1 for result in results if not result.allowed)

  assert allowed_count == 10
  assert denied_count == 15
  assert all(result.retry_after >= 1 for result in results if not result.allowed)


@pytest.mark.asyncio
async def test_concurrent_requests_per_client() -> None:
  limiter = SlidingWindowLimiter(
    InMemoryBackend(),
    RateLimitConfig(max_requests=3, window_seconds=60),
  )
  base_time = 1_700_000_000_000

  async def burst(client_id: str) -> list[bool]:
    results = await asyncio.gather(*[limiter.is_allowed(client_id, now_ms=base_time) for _ in range(6)])
    return [result.allowed for result in results]

  client_results = await asyncio.gather(
    burst("client-1"),
    burst("client-2"),
    burst("client-3"),
  )

  for results in client_results:
    assert sum(results) == 3
    assert len(results) - sum(results) == 3


@pytest.fixture
async def client() -> AsyncClient:
  app = create_app(max_requests=3, window_seconds=60, use_redis=False)
  transport = ASGITransport(app=app)
  async with AsyncClient(transport=transport, base_url="http://test") as http_client:
    yield http_client


@pytest.mark.asyncio
async def test_middleware_returns_429_with_retry_after(client: AsyncClient) -> None:
  for _ in range(3):
    response = await client.get("/api/resource")
    assert response.status_code == 200

  blocked = await client.get("/api/resource")
  assert blocked.status_code == 429
  assert blocked.headers["retry-after"].isdigit()
  assert int(blocked.headers["retry-after"]) >= 1
  assert blocked.headers["x-ratelimit-limit"] == "3"
  assert blocked.headers["x-ratelimit-remaining"] == "0"
  assert blocked.headers["content-type"] == "application/problem+json"
  problem = blocked.json()
  assert problem["status"] == 429
  assert problem["title"] == "Too Many Requests"
  assert problem["instance"] == "/api/resource"


@pytest.mark.asyncio
async def test_health_endpoint_is_exempt(client: AsyncClient) -> None:
  for _ in range(10):
    response = await client.get("/health")
    assert response.status_code == 200


@pytest.mark.asyncio
async def test_api_key_takes_precedence_over_ip() -> None:
  app = create_app(max_requests=3, window_seconds=60, use_redis=False, api_keys=["key-a", "key-b"])
  async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
    await _assert_key_isolation(client)


async def _assert_key_isolation(client: AsyncClient) -> None:
  for _ in range(3):
    response = await client.get("/api/resource", headers={"X-API-Key": "key-a"})
    assert response.status_code == 200

  blocked = await client.get("/api/resource", headers={"X-API-Key": "key-a"})
  assert blocked.status_code == 429

  other_key = await client.get("/api/resource", headers={"X-API-Key": "key-b"})
  assert other_key.status_code == 200


@pytest.mark.asyncio
async def test_concurrent_http_requests_enforce_limit() -> None:
  app = create_app(max_requests=5, window_seconds=60, use_redis=False)
  transport = ASGITransport(app=app)

  async with AsyncClient(transport=transport, base_url="http://test") as http_client:
    responses = await asyncio.gather(
      *[http_client.get("/api/resource", headers={"X-API-Key": "burst-key"}) for _ in range(20)]
    )

  status_codes = [response.status_code for response in responses]
  assert status_codes.count(200) == 5
  assert status_codes.count(429) == 15

  for response in responses:
    if response.status_code == 429:
      assert "retry-after" in response.headers


@pytest.mark.asyncio
async def test_dashboard_returns_html(client: AsyncClient) -> None:
  response = await client.get("/")
  assert response.status_code == 200
  assert "text/html" in response.headers["content-type"]
  assert "Rate Limiter Demo" in response.text


@pytest.mark.asyncio
async def test_static_styles_served(client: AsyncClient) -> None:
  response = await client.get("/static/styles.css")
  assert response.status_code == 200
  assert "text/css" in response.headers["content-type"]


@pytest.mark.asyncio
async def test_api_config_returns_limits(client: AsyncClient) -> None:
  response = await client.get("/api/config")
  assert response.status_code == 200
  data = response.json()
  assert data == {
    "algorithm": "sliding_window",
    "max_requests": 3,
    "window_seconds": 60,
    "backend": "memory",
    "failure_mode": "open",
    "demo_keys": 0,
  }

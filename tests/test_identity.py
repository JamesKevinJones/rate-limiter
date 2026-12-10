"""Client identity must not be chosen by the client (review finding 1)."""

from httpx import ASGITransport, AsyncClient

from app.main import create_app


def client_for(app, peer: str = "203.0.113.7") -> AsyncClient:  # type: ignore[no-untyped-def]
  return AsyncClient(transport=ASGITransport(app=app, client=(peer, 50000)), base_url="http://test")


async def test_random_unlisted_api_keys_share_the_ip_bucket() -> None:
  app = create_app(max_requests=3, use_redis=False, api_keys=["good-key"])
  async with client_for(app) as client:
    codes = [
      (await client.get("/api/resource", headers={"X-API-Key": f"random-{i}"})).status_code for i in range(5)
    ]
  assert codes == [200, 200, 200, 429, 429]


async def test_listed_api_key_gets_its_own_bucket() -> None:
  app = create_app(max_requests=2, use_redis=False, api_keys=["key-a", "key-b"])
  async with client_for(app) as client:
    a = [(await client.get("/api/resource", headers={"X-API-Key": "key-a"})).status_code for _ in range(3)]
    b = await client.get("/api/resource", headers={"X-API-Key": "key-b"})
    ip = await client.get("/api/resource")
  assert a == [200, 200, 429]
  assert b.status_code == 200
  assert ip.status_code == 200  # the IP bucket is separate from key-a's


async def test_no_allow_list_means_api_keys_are_ignored() -> None:
  app = create_app(max_requests=1, use_redis=False)
  async with client_for(app) as client:
    first = await client.get("/api/resource", headers={"X-API-Key": "k1"})
    second = await client.get("/api/resource", headers={"X-API-Key": "k2"})
  assert (first.status_code, second.status_code) == (200, 429)


async def test_forwarded_for_from_untrusted_peer_is_ignored() -> None:
  app = create_app(max_requests=1, use_redis=False)  # TRUSTED_PROXIES empty
  async with client_for(app, peer="198.51.100.9") as client:
    first = await client.get("/api/resource", headers={"X-Forwarded-For": "1.1.1.1"})
    second = await client.get("/api/resource", headers={"X-Forwarded-For": "2.2.2.2"})
  assert (first.status_code, second.status_code) == (200, 429)


async def test_forwarded_for_from_trusted_peer_is_used() -> None:
  app = create_app(max_requests=1, use_redis=False, trusted_proxies=["10.0.0.0/8"])
  async with client_for(app, peer="10.1.2.3") as client:
    first = await client.get("/api/resource", headers={"X-Forwarded-For": "1.1.1.1"})
    second = await client.get("/api/resource", headers={"X-Forwarded-For": "2.2.2.2"})
    repeat = await client.get("/api/resource", headers={"X-Forwarded-For": "1.1.1.1"})
  assert (first.status_code, second.status_code, repeat.status_code) == (200, 200, 429)


async def test_spoofed_left_hops_behind_trusted_proxy_are_ignored() -> None:
  # Client prepends a fake hop; the trusted proxy appends the real client IP.
  # The rightmost untrusted hop is the client, not the leftmost.
  app = create_app(max_requests=1, use_redis=False, trusted_proxies=["10.0.0.0/8"])
  async with client_for(app, peer="10.1.2.3") as client:
    first = await client.get("/api/resource", headers={"X-Forwarded-For": "9.9.9.1, 5.5.5.5"})
    second = await client.get("/api/resource", headers={"X-Forwarded-For": "9.9.9.2, 5.5.5.5"})
  assert (first.status_code, second.status_code) == (200, 429)


async def test_api_keys_and_trusted_proxies_read_from_env(monkeypatch) -> None:  # type: ignore[no-untyped-def]
  monkeypatch.setenv("RATE_LIMIT_API_KEYS", "env-key, other")
  monkeypatch.setenv("TRUSTED_PROXIES", "10.0.0.1")
  app = create_app(max_requests=1, use_redis=False)
  async with client_for(app, peer="10.0.0.1") as client:
    keyed = await client.get("/api/resource", headers={"X-API-Key": "env-key"})
    fwd = await client.get("/api/resource", headers={"X-Forwarded-For": "4.4.4.4"})
  assert (keyed.status_code, fwd.status_code) == (200, 200)

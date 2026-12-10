"""Load shedding: past MAX_IN_FLIGHT concurrent requests, reply 503 at once
instead of queueing work on a saturated event loop (ADR-012)."""

import asyncio

from httpx import ASGITransport, AsyncClient
from prometheus_client import REGISTRY

from app.main import create_app


def shed_count() -> float:
  return REGISTRY.get_sample_value("http_requests_shed_total") or 0.0


def app_with_slow_route(max_in_flight: int, gate: asyncio.Event):  # type: ignore[no-untyped-def]
  app = create_app(max_requests=1000, use_redis=False, max_in_flight=max_in_flight)

  @app.get("/slow")
  async def slow() -> dict[str, str]:
    await gate.wait()
    return {"ok": "yes"}

  return app


async def test_requests_past_the_limit_are_shed_with_problem_json() -> None:
  gate = asyncio.Event()
  app = app_with_slow_route(2, gate)
  before = shed_count()
  async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
    held = [asyncio.create_task(client.get("/slow")) for _ in range(2)]
    await asyncio.sleep(0.05)  # both are now in flight
    shed = await client.get("/api/resource")
    gate.set()
    done = await asyncio.gather(*held)

  assert [r.status_code for r in done] == [200, 200]
  assert shed.status_code == 503
  assert shed.headers["content-type"] == "application/problem+json"
  assert shed.headers["retry-after"] == "1"
  assert shed.headers["x-load-shed"] == "1"
  assert shed.json()["title"] == "Service Unavailable"
  assert shed_count() - before == 1


async def test_capacity_returns_after_requests_finish() -> None:
  gate = asyncio.Event()
  gate.set()
  app = app_with_slow_route(1, gate)
  async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
    codes = [(await client.get("/api/resource")).status_code for _ in range(5)]
  assert codes == [200] * 5  # sequential requests never exceed one in flight


async def test_health_probes_are_never_shed() -> None:
  gate = asyncio.Event()
  app = app_with_slow_route(1, gate)
  async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
    held = asyncio.create_task(client.get("/slow"))
    await asyncio.sleep(0.05)
    probes = [(await client.get(p)).status_code for p in ("/healthz", "/readyz")]
    gate.set()
    await held
  assert probes == [200, 200]


async def test_shedding_is_off_by_default(monkeypatch) -> None:  # type: ignore[no-untyped-def]
  monkeypatch.delenv("MAX_IN_FLIGHT", raising=False)
  gate = asyncio.Event()
  app = create_app(max_requests=1000, use_redis=False)

  @app.get("/slow")
  async def slow() -> dict[str, str]:
    await gate.wait()
    return {"ok": "yes"}

  async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
    held = [asyncio.create_task(client.get("/slow")) for _ in range(20)]
    await asyncio.sleep(0.05)
    extra = await client.get("/api/resource")
    gate.set()
    await asyncio.gather(*held)
  assert extra.status_code == 200


async def test_max_in_flight_read_from_env(monkeypatch) -> None:  # type: ignore[no-untyped-def]
  monkeypatch.setenv("MAX_IN_FLIGHT", "1")
  gate = asyncio.Event()
  app = create_app(max_requests=1000, use_redis=False)

  @app.get("/slow")
  async def slow() -> dict[str, str]:
    await gate.wait()
    return {"ok": "yes"}

  async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
    held = asyncio.create_task(client.get("/slow"))
    await asyncio.sleep(0.05)
    shed = await client.get("/api/resource")
    gate.set()
    await held
  assert shed.status_code == 503

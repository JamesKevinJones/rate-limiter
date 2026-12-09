"""Real Redis via Testcontainers. Skipped when Docker isn't reachable, unless
REQUIRE_DOCKER=1 (set in CI), which turns the skip into a failure so the
suite can't silently pass without running."""

import os
from collections.abc import Iterator

import pytest


def _docker_available() -> bool:
  try:
    import docker

    docker.from_env().ping()
    return True
  except Exception:
    return False


@pytest.fixture(scope="session")
def redis_url() -> Iterator[str]:
  if not _docker_available():
    if os.getenv("REQUIRE_DOCKER") == "1":
      pytest.fail("REQUIRE_DOCKER=1 but Docker is not reachable")
    pytest.skip("Docker not available; integration tests need a real Redis container")

  from testcontainers.community.redis import RedisContainer

  with RedisContainer("redis:7.4-alpine") as container:
    host = container.get_container_host_ip()
    port = container.get_exposed_port(6379)
    yield f"redis://{host}:{port}/0"

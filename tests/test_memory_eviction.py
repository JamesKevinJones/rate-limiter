"""InMemoryBackend must not keep state for idle keys forever (review finding 2)."""

import pytest

from rate_limiter.backends.memory import InMemoryBackend

T0 = 1_700_000_000_000


def sizes(backend: InMemoryBackend) -> tuple[int, int, int]:
  return len(backend._windows), len(backend._buckets), len(backend._locks)


# Still-live checkpoint per strategy: a sliding-window entry lives the whole
# 10 s window; one spent token (5 per 10 s) refills after 2 s, so the bucket
# is full again, and safe to drop, from then on.
@pytest.mark.parametrize(("strategy", "live_at"), [("sliding_window", 5), ("token_bucket", 1)])
async def test_sweep_drops_keys_idle_past_their_window(strategy: str, live_at: int) -> None:
  backend = InMemoryBackend()
  for i in range(500):
    await backend.check_rate_limit(f"k{i}", 5, 10, now_ms=T0, strategy=strategy)  # type: ignore[arg-type]
  assert max(sizes(backend)) == 500

  backend.sweep(now=T0 / 1000 + live_at)  # state still matters: nothing to drop
  assert max(sizes(backend)) == 500

  backend.sweep(now=T0 / 1000 + 11)
  assert sizes(backend) == (0, 0, 0)


async def test_sweep_keeps_active_keys_and_their_state() -> None:
  backend = InMemoryBackend()
  await backend.check_rate_limit("idle", 5, 10, now_ms=T0)
  for _ in range(5):
    await backend.check_rate_limit("busy", 5, 10, now_ms=T0 + 9_000)
  backend.sweep(now=T0 / 1000 + 11)
  assert set(backend._windows) == {"busy"}
  # The busy key's history survived, so it is still limited.
  denied = await backend.check_rate_limit("busy", 5, 10, now_ms=T0 + 11_000)
  assert denied.allowed is False


async def test_sweep_never_drops_a_held_lock() -> None:
  backend = InMemoryBackend()
  await backend.check_rate_limit("held", 5, 1, now_ms=T0)
  lock = backend._locks["held"]
  async with lock:
    backend.sweep(now=T0 / 1000 + 100)
    assert backend._locks.get("held") is lock


async def test_sweep_runs_automatically() -> None:
  backend = InMemoryBackend(sweep_every=50)
  for i in range(200):
    await backend.check_rate_limit(f"k{i}", 5, 1, now_ms=T0 + i * 100)
  # Keys older than the 1 s window are gone; only recent ones remain.
  assert len(backend._windows) < 60

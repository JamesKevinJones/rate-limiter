"""Tests-only app: the real app plus a slow endpoint, to prove in-flight
requests drain on SIGTERM before the process exits."""

import asyncio

from app.main import create_app

app = create_app(max_requests=100, window_seconds=60, use_redis=False)


@app.get("/slow")
async def slow() -> dict[str, str]:
  await asyncio.sleep(1.5)
  return {"message": "finished"}

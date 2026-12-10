"""Request-level load shedding (ADR-012).

uvicorn's --limit-concurrency counts open connections, so a client pool with
many keep-alive connections trips it permanently. This counts requests that
are actually in flight instead.
"""

from __future__ import annotations

from starlette.types import ASGIApp, Receive, Scope, Send

from rate_limiter import metrics
from rate_limiter.problem import PROBLEM_CONTENT_TYPE, problem_body


class LoadShedMiddleware:
  """Past `max_in_flight` concurrent requests, answer 503 immediately.

  Queueing more work on a saturated event loop only makes every request slow,
  including the limiter's own Redis call, which then times out and trips the
  breaker into its failure mode. Shedding keeps admitted requests fast.
  `max_in_flight <= 0` disables it. Exempt paths (health probes) always pass.
  """

  def __init__(self, app: ASGIApp, max_in_flight: int, exempt_paths: frozenset[str] = frozenset()) -> None:
    self.app = app
    self.max_in_flight = max_in_flight
    self.exempt_paths = exempt_paths
    self.in_flight = 0

  async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
    if scope["type"] != "http" or self.max_in_flight <= 0 or scope.get("path") in self.exempt_paths:
      await self.app(scope, receive, send)
      return

    if self.in_flight >= self.max_in_flight:
      metrics.SHED.inc()
      body = problem_body(
        503, "Service Unavailable", "Server at capacity; retry shortly.", instance=scope.get("path")
      )
      await send(
        {
          "type": "http.response.start",
          "status": 503,
          "headers": [
            (b"content-type", PROBLEM_CONTENT_TYPE),
            (b"content-length", str(len(body)).encode()),
            (b"retry-after", b"1"),
            (b"x-load-shed", b"1"),
          ],
        }
      )
      await send({"type": "http.response.body", "body": body})
      return

    self.in_flight += 1
    try:
      await self.app(scope, receive, send)
    finally:
      self.in_flight -= 1

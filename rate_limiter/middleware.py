from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from rate_limiter.algorithms.sliding_window import SlidingWindowLimiter

KeyFunc = Callable[[Scope], Awaitable[str] | str]


def client_ip_from_scope(scope: Scope) -> str:
  headers = dict(scope.get("headers", []))
  forwarded_for = headers.get(b"x-forwarded-for", b"").decode("latin-1")
  if forwarded_for:
    return forwarded_for.split(",")[0].strip()

  client = scope.get("client")
  if client:
    return client[0]

  return "unknown"


async def api_key_or_ip(scope: Scope) -> str:
  headers = dict(scope.get("headers", []))
  api_key = headers.get(b"x-api-key", b"").decode("latin-1").strip()
  if api_key:
    return f"apikey:{api_key}"
  return f"ip:{client_ip_from_scope(scope)}"


class RateLimitMiddleware:
  """ASGI middleware that enforces per-client sliding window rate limits."""

  def __init__(
    self,
    app: ASGIApp,
    limiter: SlidingWindowLimiter,
    key_func: KeyFunc | None = None,
    exempt_paths: set[str] | None = None,
  ) -> None:
    self.app = app
    self.limiter = limiter
    self.key_func = key_func or api_key_or_ip
    self.exempt_paths = exempt_paths or set()

  async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
    if scope["type"] != "http":
      await self.app(scope, receive, send)
      return

    path = scope.get("path", "")
    if path in self.exempt_paths or path.startswith("/static"):
      await self.app(scope, receive, send)
      return

    key_result = self.key_func(scope)
    identifier = await key_result if isinstance(key_result, Awaitable) else key_result

    result = await self.limiter.is_allowed(identifier)

    if not result.allowed:
      await self._send_rate_limited(send, result)
      return

    async def send_wrapper(message: Message) -> None:
      if message["type"] == "http.response.start":
        headers = list(message.get("headers", []))
        headers.extend(self._rate_limit_headers(result))
        message = {**message, "headers": headers}
      await send(message)

    await self.app(scope, receive, send_wrapper)

  def _rate_limit_headers(self, result: Any) -> list[tuple[bytes, bytes]]:
    return [
      (b"x-ratelimit-limit", str(result.limit).encode()),
      (b"x-ratelimit-remaining", str(result.remaining).encode()),
    ]

  async def _send_rate_limited(self, send: Send, result: Any) -> None:
    body = b'{"detail":"Too Many Requests"}'
    await send(
      {
        "type": "http.response.start",
        "status": 429,
        "headers": [
          (b"content-type", b"application/json"),
          (b"retry-after", str(result.retry_after).encode()),
          *self._rate_limit_headers(result),
        ],
      }
    )
    await send({"type": "http.response.body", "body": body})

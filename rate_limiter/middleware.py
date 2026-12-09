from __future__ import annotations

from collections.abc import Awaitable, Callable

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from rate_limiter.limiter import RateLimiter
from rate_limiter.models import RateLimitResult
from rate_limiter.problem import PROBLEM_CONTENT_TYPE, problem_body

KeyFunc = Callable[[Scope], Awaitable[str] | str]


def client_ip_from_scope(scope: Scope) -> str:
  headers = dict(scope.get("headers", []))
  forwarded_for: str = headers.get(b"x-forwarded-for", b"").decode("latin-1")
  if forwarded_for:
    return forwarded_for.split(",")[0].strip()

  client = scope.get("client")
  if client:
    return str(client[0])

  return "unknown"


async def api_key_or_ip(scope: Scope) -> str:
  headers = dict(scope.get("headers", []))
  api_key = headers.get(b"x-api-key", b"").decode("latin-1").strip()
  if api_key:
    return f"apikey:{api_key}"
  return f"ip:{client_ip_from_scope(scope)}"


class RateLimitMiddleware:
  """ASGI middleware that enforces per-client rate limits.

  Denied requests get 429 (limit hit) or 503 (backend down, fail-closed), both as
  RFC 7807 problem+json. Degraded decisions carry `x-ratelimit-degraded`.
  """

  def __init__(
    self,
    app: ASGIApp,
    limiter: RateLimiter,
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
      await self._send_rate_limited(send, result, path)
      return

    async def send_wrapper(message: Message) -> None:
      if message["type"] == "http.response.start":
        headers = list(message.get("headers", []))
        headers.extend(self._rate_limit_headers(result))
        message = {**message, "headers": headers}
      await send(message)

    await self.app(scope, receive, send_wrapper)

  def _rate_limit_headers(self, result: RateLimitResult) -> list[tuple[bytes, bytes]]:
    headers = [(b"x-ratelimit-limit", str(result.limit).encode())]
    if result.degraded:
      mode = b"fail-open" if result.allowed else b"fail-closed"
      headers.append((b"x-ratelimit-degraded", mode))
    else:
      headers.append((b"x-ratelimit-remaining", str(result.remaining).encode()))
    return headers

  async def _send_rate_limited(self, send: Send, result: RateLimitResult, path: str) -> None:
    if result.degraded:
      status, title = 503, "Service Unavailable"
      detail = "Rate limit backend unavailable; failing closed."
    else:
      status, title = 429, "Too Many Requests"
      detail = f"Rate limit of {result.limit} requests exceeded. Retry after {result.retry_after}s."
    body = problem_body(status, title, detail, instance=path)
    await send(
      {
        "type": "http.response.start",
        "status": status,
        "headers": [
          (b"content-type", PROBLEM_CONTENT_TYPE),
          (b"content-length", str(len(body)).encode()),
          (b"retry-after", str(result.retry_after).encode()),
          *self._rate_limit_headers(result),
        ],
      }
    )
    await send({"type": "http.response.body", "body": body})

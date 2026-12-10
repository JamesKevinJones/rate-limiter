from __future__ import annotations

import ipaddress
from collections.abc import Awaitable, Callable, Iterable

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from rate_limiter.limiter import RateLimiter
from rate_limiter.models import RateLimitResult
from rate_limiter.problem import PROBLEM_CONTENT_TYPE, problem_body

KeyFunc = Callable[[Scope], Awaitable[str] | str]


IPNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network


def parse_networks(values: Iterable[str]) -> tuple[IPNetwork, ...]:
  """'10.0.0.0/8, 192.168.1.5' -> networks. A bare IP becomes a /32 or /128."""
  return tuple(ipaddress.ip_network(v.strip(), strict=False) for v in values if v.strip())


def _in_networks(ip: str, networks: tuple[IPNetwork, ...]) -> bool:
  try:
    addr = ipaddress.ip_address(ip)
  except ValueError:
    return False
  return any(addr in net for net in networks)


def client_ip_from_scope(scope: Scope, trusted_proxies: tuple[IPNetwork, ...] = ()) -> str:
  """The socket peer, unless the peer is a trusted proxy.

  Behind trusted proxies, X-Forwarded-For is read right to left and the first
  hop that is not itself a trusted proxy is the client. Hops further left were
  written by the client and can say anything, so they are never used.
  """
  client = scope.get("client")
  peer = str(client[0]) if client else "unknown"
  if not trusted_proxies or not _in_networks(peer, trusted_proxies):
    return peer

  headers = dict(scope.get("headers", []))
  forwarded: str = headers.get(b"x-forwarded-for", b"").decode("latin-1")
  hops = [h.strip() for h in forwarded.split(",") if h.strip()]
  for hop in reversed(hops):
    if not _in_networks(hop, trusted_proxies):
      return hop
  return hops[0] if hops else peer


def make_key_func(
  api_keys: Iterable[str] = (), trusted_proxies: tuple[IPNetwork, ...] = ()
) -> Callable[[Scope], str]:
  """Identity = an allow-listed X-API-Key, else the client IP.

  An unlisted key is ignored rather than trusted: otherwise every request could
  carry a fresh random key and get a fresh, empty bucket.
  """
  allowed = frozenset(k for k in api_keys if k)

  def key_func(scope: Scope) -> str:
    if allowed:
      headers = dict(scope.get("headers", []))
      api_key = headers.get(b"x-api-key", b"").decode("latin-1").strip()
      if api_key in allowed:
        return f"apikey:{api_key}"
    return f"ip:{client_ip_from_scope(scope, trusted_proxies)}"

  return key_func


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
    self.key_func = key_func or make_key_func()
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

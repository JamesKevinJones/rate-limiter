"""Structured JSON logging and X-Request-ID correlation."""

from __future__ import annotations

import json
import logging
import re
import sys
import time
import uuid
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import Any

from starlette.routing import Match
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from rate_limiter import metrics
from rate_limiter.problem import PROBLEM_CONTENT_TYPE, problem_body
from rate_limiter.tracing import current_trace_id

request_id_var: ContextVar[str | None] = ContextVar("request_id", default=None)

REQUEST_ID_HEADER = b"x-request-id"
# Accept a caller's ID only if it is short and boring, so it can't inject into logs.
_VALID_REQUEST_ID = re.compile(r"^[A-Za-z0-9._-]{1,128}$")

access_logger = logging.getLogger("rate_limiter.access")
error_logger = logging.getLogger("rate_limiter.error")


def route_template(scope: Scope) -> str:
  """The matched route's template, e.g. "/items/{id}", to keep label cardinality bounded.

  The router sets scope["route"] only for requests that reach it. A 429 or a
  shed 503 is answered before that, so match the app's routes here instead.
  """
  route = scope.get("route")
  if route is None:
    for candidate in getattr(scope.get("app"), "routes", ()):
      match, _ = candidate.matches(scope)
      if match == Match.FULL:
        route = candidate
        break
  return str(getattr(route, "path", None) or "unmatched")


class JsonFormatter(logging.Formatter):
  def format(self, record: logging.LogRecord) -> str:
    payload: dict[str, Any] = {
      "ts": datetime.fromtimestamp(record.created, UTC).isoformat(timespec="milliseconds"),
      "level": record.levelname.lower(),
      "logger": record.name,
      "msg": record.getMessage(),
    }
    request_id = request_id_var.get()
    if request_id:
      payload["request_id"] = request_id
    trace_id = current_trace_id()
    if trace_id:
      payload["trace_id"] = trace_id
    fields = getattr(record, "fields", None)
    if isinstance(fields, dict):
      payload.update(fields)
    if record.exc_info:
      payload["exc"] = self.formatException(record.exc_info)
    return json.dumps(payload, default=str)


def configure_logging(level: str = "INFO") -> None:
  handler = logging.StreamHandler(sys.stdout)
  handler.setFormatter(JsonFormatter())
  root = logging.getLogger()
  root.handlers[:] = [handler]
  root.setLevel(level.upper())
  # uvicorn's own loggers go through the same JSON handler; its access log is
  # replaced by RequestContextMiddleware's, which carries request_id and duration.
  for name in ("uvicorn", "uvicorn.error"):
    logging.getLogger(name).handlers[:] = []
    logging.getLogger(name).propagate = True
  logging.getLogger("uvicorn.access").disabled = True


class RequestContextMiddleware:
  """Outermost ASGI layer: assigns a request ID, echoes it, logs one access line."""

  def __init__(self, app: ASGIApp) -> None:
    self.app = app

  async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
    if scope["type"] != "http":
      await self.app(scope, receive, send)
      return

    incoming = dict(scope.get("headers", [])).get(REQUEST_ID_HEADER, b"").decode("latin-1")
    request_id = incoming if _VALID_REQUEST_ID.match(incoming) else uuid.uuid4().hex
    token = request_id_var.set(request_id)
    start = time.perf_counter()
    status = 500
    started = False

    async def send_wrapper(message: Message) -> None:
      nonlocal status, started
      if message["type"] == "http.response.start":
        status = message["status"]
        started = True
        headers = [(k, v) for k, v in message.get("headers", []) if k.lower() != REQUEST_ID_HEADER]
        headers.append((REQUEST_ID_HEADER, request_id.encode()))
        message = {**message, "headers": headers}
      await send(message)

    try:
      await self.app(scope, receive, send_wrapper)
    except Exception:
      if started:
        raise  # too late for a clean 500; let the server close the connection
      # Answer here rather than in Starlette's ServerErrorMiddleware, which sits
      # outside this layer and would send a 500 without the request ID.
      error_logger.exception("unhandled error", extra={"fields": {"path": scope.get("path")}})
      body = problem_body(500, "Internal Server Error", "Unexpected error.", instance=scope.get("path"))
      await send_wrapper(
        {
          "type": "http.response.start",
          "status": 500,
          "headers": [(b"content-type", PROBLEM_CONTENT_TYPE), (b"content-length", str(len(body)).encode())],
        }
      )
      await send_wrapper({"type": "http.response.body", "body": body})
    finally:
      elapsed = time.perf_counter() - start
      route = route_template(scope)
      method = str(scope.get("method", ""))
      metrics.HTTP_REQUESTS.labels(method, route, str(status)).inc()
      metrics.HTTP_DURATION.labels(method, route).observe(elapsed)
      access_logger.info(
        "request",
        extra={
          "fields": {
            "request_id": request_id,
            "trace_id": current_trace_id(),
            "method": scope.get("method"),
            "path": scope.get("path"),
            "status": status,
            "duration_ms": round(elapsed * 1000, 3),
          }
        },
      )
      request_id_var.reset(token)

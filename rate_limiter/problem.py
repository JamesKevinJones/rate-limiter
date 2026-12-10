"""RFC 7807 Problem Details responses for raw ASGI code."""

from __future__ import annotations

import json
from typing import Any

PROBLEM_CONTENT_TYPE = b"application/problem+json"


def problem_body(status: int, title: str, detail: str, instance: str | None = None, **extra: Any) -> bytes:
  body: dict[str, Any] = {"type": "about:blank", "title": title, "status": status, "detail": detail}
  if instance:
    body["instance"] = instance
  body.update(extra)
  return json.dumps(body).encode()

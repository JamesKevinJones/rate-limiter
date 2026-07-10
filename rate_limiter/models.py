from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class RateLimitResult:
  allowed: bool
  limit: int
  remaining: int
  retry_after: int

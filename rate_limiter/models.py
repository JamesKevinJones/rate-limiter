from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class RateLimitResult:
  allowed: bool
  limit: int
  remaining: int
  retry_after: int
  # True when the decision came from the failure-mode fallback, not the backend.
  degraded: bool = False

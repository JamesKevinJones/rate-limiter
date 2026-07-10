from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class RateLimitConfig:
  max_requests: int = 10
  window_seconds: int = 60
  key_prefix: str = "ratelimit"

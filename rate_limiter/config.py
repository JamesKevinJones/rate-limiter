from dataclasses import dataclass
from typing import Literal

Strategy = Literal["sliding_window", "token_bucket"]
FailureMode = Literal["open", "closed"]

STRATEGIES: tuple[Strategy, ...] = ("sliding_window", "token_bucket")
FAILURE_MODES: tuple[FailureMode, ...] = ("open", "closed")


@dataclass(frozen=True, slots=True)
class RateLimitConfig:
  max_requests: int = 10
  window_seconds: int = 60
  key_prefix: str = "ratelimit"
  strategy: Strategy = "sliding_window"
  # What to do when the backend (Redis) is unreachable or the breaker is open.
  # "open" lets traffic through unprotected; "closed" rejects it with 503.
  failure_mode: FailureMode = "open"
  backend_timeout_seconds: float = 0.25
  breaker_failure_rate: float = 0.5
  breaker_min_calls: int = 20
  breaker_window_seconds: float = 10.0
  breaker_reset_seconds: float = 5.0
  breaker_consecutive_failures: int = 5

  def __post_init__(self) -> None:
    if self.max_requests < 1:
      raise ValueError("max_requests must be >= 1")
    if self.window_seconds < 1:
      raise ValueError("window_seconds must be >= 1")
    if self.strategy not in STRATEGIES:
      raise ValueError(f"strategy must be one of {STRATEGIES}, got {self.strategy!r}")
    if self.failure_mode not in FAILURE_MODES:
      raise ValueError(f"failure_mode must be one of {FAILURE_MODES}, got {self.failure_mode!r}")

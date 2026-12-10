from abc import ABC, abstractmethod

from rate_limiter.config import Strategy
from rate_limiter.models import RateLimitResult


class RateLimitBackend(ABC):
  name: str = "base"

  @abstractmethod
  async def check_rate_limit(
    self,
    key: str,
    max_requests: int,
    window_seconds: int,
    now_ms: int | None = None,
    strategy: Strategy = "sliding_window",
  ) -> RateLimitResult:
    raise NotImplementedError

  async def ping(self) -> bool:
    """Readiness check. Raises or returns False when the backend is unusable."""
    return True

  @abstractmethod
  async def close(self) -> None:
    raise NotImplementedError

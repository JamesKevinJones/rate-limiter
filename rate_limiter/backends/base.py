from abc import ABC, abstractmethod

from rate_limiter.models import RateLimitResult


class RateLimitBackend(ABC):
  @abstractmethod
  async def check_rate_limit(
    self,
    key: str,
    max_requests: int,
    window_seconds: int,
    now_ms: int | None = None,
  ) -> RateLimitResult:
    raise NotImplementedError

  @abstractmethod
  async def close(self) -> None:
    raise NotImplementedError

from rate_limiter.backends.memory import InMemoryBackend
from rate_limiter.config import RateLimitConfig
from rate_limiter.limiter import RateLimiter
from rate_limiter.middleware import RateLimitMiddleware
from rate_limiter.models import RateLimitResult
from rate_limiter.resilience import CircuitBreaker

SlidingWindowLimiter = RateLimiter

__all__ = [
  "CircuitBreaker",
  "InMemoryBackend",
  "RateLimitConfig",
  "RateLimitMiddleware",
  "RateLimitResult",
  "RateLimiter",
  "RedisBackend",
  "SlidingWindowLimiter",
]


def __getattr__(name: str) -> object:
  if name == "RedisBackend":
    from rate_limiter.backends.redis_backend import RedisBackend

    return RedisBackend
  raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

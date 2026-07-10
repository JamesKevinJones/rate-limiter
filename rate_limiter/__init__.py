from rate_limiter.algorithms.sliding_window import SlidingWindowLimiter
from rate_limiter.backends.memory import InMemoryBackend
from rate_limiter.config import RateLimitConfig
from rate_limiter.middleware import RateLimitMiddleware
from rate_limiter.models import RateLimitResult

__all__ = [
    "InMemoryBackend",
    "RateLimitConfig",
    "RateLimitMiddleware",
    "RateLimitResult",
    "RedisBackend",
    "SlidingWindowLimiter",
]


def __getattr__(name: str):
  if name == "RedisBackend":
    from rate_limiter.backends.redis_backend import RedisBackend

    return RedisBackend
  raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

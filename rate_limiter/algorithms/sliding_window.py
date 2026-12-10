"""Backward-compatible import path. The limiter now supports several strategies."""

from rate_limiter.limiter import RateLimiter

SlidingWindowLimiter = RateLimiter

__all__ = ["RateLimiter", "SlidingWindowLimiter"]

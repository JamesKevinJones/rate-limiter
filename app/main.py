import os
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from rate_limiter.algorithms.sliding_window import SlidingWindowLimiter
from rate_limiter.backends.memory import InMemoryBackend
from rate_limiter.config import RateLimitConfig
from rate_limiter.middleware import RateLimitMiddleware

STATIC_DIR = Path(__file__).parent / "static"


def create_app(
  max_requests: int | None = None,
  window_seconds: int | None = None,
  use_redis: bool | None = None,
  redis_url: str | None = None,
) -> FastAPI:
  max_requests = max_requests if max_requests is not None else int(os.getenv("RATE_LIMIT_MAX", "10"))
  window_seconds = (
    window_seconds if window_seconds is not None else int(os.getenv("RATE_LIMIT_WINDOW", "60"))
  )
  if use_redis is None:
    use_redis = os.getenv("USE_REDIS", "false").lower() in {"1", "true", "yes"}
  redis_url = redis_url or os.getenv("REDIS_URL", "redis://localhost:6379/0")

  config = RateLimitConfig(max_requests=max_requests, window_seconds=window_seconds)

  if use_redis:
    from redis.asyncio import Redis

    from rate_limiter.backends.redis_backend import RedisBackend

    redis = Redis.from_url(redis_url, decode_responses=False)
    backend = RedisBackend(redis)
  else:
    backend = InMemoryBackend()

  limiter = SlidingWindowLimiter(backend, config)

  @asynccontextmanager
  async def lifespan(app: FastAPI):
    yield
    await limiter.close()

  app = FastAPI(title="Rate Limiter Demo", lifespan=lifespan)
  app.add_middleware(
    RateLimitMiddleware,
    limiter=limiter,
    exempt_paths={"/", "/health", "/api/config", "/docs", "/redoc", "/openapi.json"},
  )
  if STATIC_DIR.is_dir():
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

  @app.get("/")
  async def dashboard() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html")

  @app.get("/health")
  async def health() -> dict[str, str]:
    return {"status": "ok"}

  @app.get("/api/config")
  async def api_config() -> dict[str, int | str]:
    return {
      "algorithm": "sliding_window",
      "max_requests": config.max_requests,
      "window_seconds": config.window_seconds,
      "backend": "redis" if use_redis else "memory",
    }

  @app.get("/api/resource")
  async def resource() -> dict[str, str]:
    return {"message": "success"}

  return app


app = create_app()


def main() -> None:
  import uvicorn

  uvicorn.run("app.main:app", host="127.0.0.1", port=8000, reload=True)

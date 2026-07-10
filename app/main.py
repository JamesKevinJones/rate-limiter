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
  max_requests: int = 10,
  window_seconds: int = 60,
  use_redis: bool = False,
  redis_url: str = "redis://localhost:6379/0",
) -> FastAPI:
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
    }

  @app.get("/api/resource")
  async def resource() -> dict[str, str]:
    return {"message": "success"}

  return app


app = create_app()


def main() -> None:
  import uvicorn

  uvicorn.run("app.main:app", host="127.0.0.1", port=8000, reload=True)

# Rate Limiter

A production-ready API rate limiter built with **FastAPI** and **Redis** (or in-memory for local dev). It uses a sliding window algorithm, returns proper `HTTP 429` responses with `Retry-After` headers, and includes a live interactive demo you can open in your browser.

![Python](https://img.shields.io/badge/python-3.11%2B-blue)
![FastAPI](https://img.shields.io/badge/FastAPI-ready-009688)
![Redis](https://img.shields.io/badge/Redis-optional-red)

---

## What it does

Protects your API from abuse by limiting how many requests each client can make within a time window.

| Client identified by | Default limit | On exceed |
|---------------------|---------------|-----------|
| `X-API-Key` header (preferred) | 10 requests / 60 seconds | `429 Too Many Requests` + `Retry-After` |
| Client IP (fallback) | 10 requests / 60 seconds | `429 Too Many Requests` + `Retry-After` |

**Algorithm:** Sliding window log — each request is timestamped; old entries fall out of the window automatically. More accurate than fixed windows, handles bursts cleanly.

---

**Live demo:** https://rate-limiter-beige.vercel.app

## Try it in 30 seconds

```bash
# 1. Clone and install
git clone https://github.com/JamesKevinJones/rate-limiter.git
cd rate-limiter
python -m pip install -e ".[dev]"

# 2. Start the server
python -m uvicorn app.main:app --reload

# 3. Open the demo dashboard
# http://127.0.0.1:8000
```

The dashboard lets you fire burst requests, watch `200` vs `429` responses live, and see rate-limit headers in a table — no curl required.

Default backend is **in-memory** (zero config). Set `USE_REDIS=true` and `REDIS_URL=...` for Redis.

---

## Live demo dashboard

| URL | What it does |
|-----|--------------|
| [`/`](http://127.0.0.1:8000/) | Interactive demo — burst tester, config panel, results table |
| [`/api/resource`](http://127.0.0.1:8000/api/resource) | Rate-limited endpoint (try this from the dashboard) |
| [`/api/config`](http://127.0.0.1:8000/api/config) | Current limit settings (JSON) |
| [`/health`](http://127.0.0.1:8000/health) | Health check |
| [`/docs`](http://127.0.0.1:8000/docs) | Swagger API docs |

---

## How it works

```
Request → Middleware → Identify client (API key or IP)
                    → Sliding window check (Redis or in-memory)
                    → Allow (200 + X-RateLimit-*) or Block (429 + Retry-After)
```

**Backends**

- **In-memory** — zero setup, great for tests and local dev (default)
- **Redis** — atomic Lua scripts, scales across multiple server instances

---

## Quick API examples

**Allowed request**

```bash
curl -i http://localhost:8000/api/resource
```

```http
HTTP/1.1 200 OK
X-RateLimit-Limit: 10
X-RateLimit-Remaining: 9
```

**Rate limited**

```bash
# After exceeding the limit:
curl -i http://localhost:8000/api/resource
```

```http
HTTP/1.1 429 Too Many Requests
Retry-After: 42
X-RateLimit-Limit: 10
X-RateLimit-Remaining: 0

{"detail":"Too Many Requests"}
```

**Per API key**

```bash
curl -i -H "X-API-Key: my-app-key" http://localhost:8000/api/resource
```

Each API key gets its own independent rate-limit bucket.

---

## Project structure

```
rate-limiter/
├── app/
│   ├── main.py              # FastAPI app + demo dashboard routes
│   └── static/              # Dashboard UI (HTML, CSS, JS)
├── rate_limiter/
│   ├── middleware.py        # ASGI rate-limit middleware
│   ├── algorithms/          # Sliding window implementation
│   └── backends/            # In-memory + Redis backends
└── tests/                   # Async tests incl. concurrency checks
```

---

## Configuration

Default: **10 requests per 60 seconds** per client.

To use Redis in production, update `create_app()` in `app/main.py`:

```python
app = create_app(
    max_requests=100,
    window_seconds=60,
    use_redis=True,
    redis_url="redis://localhost:6379/0",
)
```

Or wire it to environment variables in your deployment.

---

## Run tests

```bash
python -m pytest -v
```

13 tests cover sliding window logic, concurrent request handling, middleware `429` responses, and the demo website routes.

---

## Use in your own FastAPI app

```python
from rate_limiter import InMemoryBackend, RateLimitConfig, RateLimitMiddleware, SlidingWindowLimiter

config = RateLimitConfig(max_requests=10, window_seconds=60)
limiter = SlidingWindowLimiter(InMemoryBackend(), config)

app.add_middleware(
    RateLimitMiddleware,
    limiter=limiter,
    exempt_paths={"/health", "/docs"},
)
```

---

## Requirements

- Python 3.11+
- Redis (optional — only needed for production / multi-instance deployments)

---

## License

MIT

# rate-limiter

A distributed rate limiter for FastAPI. Every decision is one atomic Redis Lua
script, so any number of replicas sharing a key admit exactly the limit, never
more. Redis outages go through a circuit breaker, and the fail-open or
fail-closed behaviour is yours to choose.

[![ci](https://github.com/JamesKevinJones/rate-limiter/actions/workflows/ci.yml/badge.svg)](https://github.com/JamesKevinJones/rate-limiter/actions/workflows/ci.yml)

**Demo (in-memory backend, single instance):** https://rate-limiter-beige.vercel.app

## Why

A rate limiter that reads a counter, decides, then writes is correct with one
server and wrong with two: both replicas read "99 of 100" and both admit. This
project is about the parts a tutorial limiter skips:

- correctness under concurrency across processes,
- what happens when Redis is slow or down,
- proving it with real Redis, real processes and a load test, not assertions on mocks.

## Architecture

```mermaid
flowchart LR
  client([Client]) -->|allow-listed X-API-Key, else IP| lb{{Docker DNS}}
  lb --> a1[API replica 1]
  lb --> a2[API replica 2]
  subgraph api [FastAPI process]
    direction TB
    rc[RequestContext<br/>X-Request-ID, JSON log, RED metrics] --> rl[RateLimitMiddleware]
    rl --> lim[RateLimiter<br/>timeout + circuit breaker]
    lim -->|breaker open / error| fb[[fail-open: allow<br/>fail-closed: 503]]
  end
  a1 -.- api
  lim -->|EVALSHA one atomic script| redis[(Redis 7.4)]
  a1 & a2 -->|/metrics| prom[(Prometheus)] --> graf[Grafana dashboard]
  a1 & a2 -->|OTLP| jaeger[(Jaeger)]
```

Design decisions and their trade-offs are in [DECISIONS.md](DECISIONS.md). The short version:

- **Atomic Lua via `EVALSHA`.** Scripts are loaded once with `SCRIPT LOAD`. After
  a Redis restart (`NOSCRIPT`) they reload and retry automatically (ADR-001).
- **Two strategies:** `sliding_window` (exact, O(limit) memory) or `token_bucket`
  (O(1) memory, allows bursts), switched with one env var (ADR-002).
- **The Redis server clock decides**, so clock skew between replicas can't move the window (ADR-003).
- **Circuit breaker plus a chosen failure mode.** `open` keeps the API up but
  unprotected, `closed` returns 503. Both are visible in headers and metrics (ADR-004).
- **`/healthz` never touches Redis; `/readyz` does.** A Redis outage removes
  replicas from rotation without restarting them (ADR-005).
- **SIGTERM drains in-flight requests** before the Redis pool closes. A test proves it (ADR-006).

## Results

From the `benchmark` CI job: `docker compose up`, then k6 with **500 VUs** on
the same Docker network. 250 VUs hammer **one** key while 250 spread over
per-VU keys, for 30 s, against 2 API replicas and limit 1000 per 60 s.

> TODO(kevin): numbers pending the first CI run on this branch. They are copied
> from that run's job summary, with the run link, runner specs and commit SHA.
> None are filled in by hand.

| Scenario | VUs | Requests | req/s | p50 ms | p95 ms | p99 ms |
|---|---|---|---|---|---|---|
| contention (1 key) | 250 | pending | pending | pending | pending | pending |
| multi_tenant (250 keys) | 250 | pending | pending | pending | pending | pending |

| Correctness check | Result |
|---|---|
| Hot key admitted (limit 1000, 2 replicas, 250 VUs) | pending |
| Degraded (fallback) responses | pending |
| 8 processes × 50 concurrent requests, one key, limit 100 (Testcontainers) | pending: the test asserts exactly 100 for both strategies |

These are GitHub-hosted 4-vCPU runners, with k6, both replicas, Redis and the
monitoring stack on one VM. Treat the absolute latency as pessimistic. The
correctness rows don't depend on hardware.

Reproduce:

```bash
docker compose up -d --build --wait
docker run --rm --network rate-limiter_default -v "$PWD/benchmarks:/bench:ro" \
  grafana/k6:1.8.3 run -e BASE_URL=http://api:8000 -e LIMIT=100 /bench/k6-load-test.js
```

`LIMIT` must match `RATE_LIMIT_MAX` (compose defaults to 100; CI uses 1000).

## Quickstart

Everything (2 API replicas, Redis, Prometheus, Grafana, Jaeger):

```bash
cp .env.example .env      # optional; defaults are safe
docker compose up --build
```

| URL | What |
|---|---|
| http://localhost:8000 | Demo dashboard (replica 1; replica 2 is on 8001) |
| http://localhost:8000/docs | OpenAPI / Swagger UI |
| http://localhost:3000 | Grafana: allow/deny rates, p50/p99 limiter overhead, Redis latency, fallbacks, breaker |
| http://localhost:9090 | Prometheus |
| http://localhost:16686 | Jaeger traces |

Without Docker (in-memory backend, one process):

```bash
python -m venv .venv && .venv/bin/pip install -e ".[dev]"   # Windows: .venv\Scripts\pip
python -m uvicorn app.main:app
```

## API behaviour

| Endpoint | Limited | Notes |
|---|---|---|
| `GET /api/resource` | yes | The protected demo endpoint |
| `GET /healthz` | no | Liveness, always 200 while the process runs |
| `GET /readyz` | no | 200 if Redis answers PING, else 503 problem+json |
| `GET /metrics` | no | Prometheus exposition; only exists with `METRICS_ENABLED=true` (on in compose, off by default) |
| `GET /api/config` | no | Active strategy, limits, backend, failure mode |

Response headers: `X-RateLimit-Limit`, `X-RateLimit-Remaining`, `Retry-After`
on denial, `X-Request-ID` always, and `X-RateLimit-Degraded: fail-open|fail-closed`
when the decision came from the fallback.

Denials are [RFC 7807](https://www.rfc-editor.org/rfc/rfc7807) `application/problem+json`:

```json
{"type": "about:blank", "title": "Too Many Requests", "status": 429,
 "detail": "Rate limit of 100 requests exceeded. Retry after 42s.", "instance": "/api/resource"}
```

Configuration lives in [.env.example](.env.example), where every variable is documented.

## Tests and CI

```bash
ruff format --check . && ruff check . && mypy
pytest                       # unit tests; integration tests skip without Docker
REQUIRE_DOCKER=1 pytest      # what CI runs: also needs Docker for Testcontainers
```

- **Unit tests:** both strategies on both backends, with the real Lua running on
  fakeredis. Also the breaker state machine, fail-open and fail-closed,
  timeouts, request IDs, JSON logs, metrics, and a real-process SIGTERM drain.
- **Integration tests** (Testcontainers, `redis:7.4-alpine`): multi-process contention
  on one key, `NOSCRIPT` after `SCRIPT FLUSH`, key TTLs, and a really
  unreachable Redis.
- **CI** ([ci.yml](.github/workflows/ci.yml)) runs in this order: ruff and mypy,
  then pytest with Testcontainers, then the Docker build with a smoke test, a
  graceful-stop check and a Trivy scan (fails on fixable CRITICAL/HIGH), then the
  compose stack with the observability wiring checks and the k6 benchmark.

## Project layout

```
rate_limiter/
  scripts.py         Lua: sliding-window log, token bucket
  backends/          redis_backend.py (EVALSHA + NOSCRIPT reload), memory.py
  limiter.py         strategy + timeout + breaker + metrics/spans
  resilience.py      CircuitBreaker
  middleware.py      ASGI rate-limit middleware, problem+json
  observability.py   X-Request-ID, JSON logs, RED metrics
  metrics.py, tracing.py
app/main.py          FastAPI app, /healthz /readyz /metrics
infra/               Prometheus config, Grafana provisioning + dashboard
benchmarks/          k6-load-test.js
tests/               unit; tests/integration = Testcontainers
```

## Limitations

- Identity is an allow-listed `X-API-Key` (`RATE_LIMIT_API_KEYS`), else the client IP.
  `X-Forwarded-For` counts only from `TRUSTED_PROXIES`. Keys come from an env var, not
  a key store (ADR-010).
- The breaker is per process, so each replica discovers a Redis outage on its own.
- One Redis is a single point of failure for the shared limit. Failure mode decides
  what that costs. Redis Cluster works (one key per script), but it isn't tested here.
- The Vercel demo runs the in-memory backend: it's one serverless instance, so its
  limits aren't shared or durable. Visitors get separate buckets only when
  `RATE_LIMIT_DEMO_KEYS` is set: the page hands each visitor a public `demo-<n>`
  key, so abuse is capped at N x limit (ADR-010). Without it, everyone shares one
  bucket.

## Licence

MIT

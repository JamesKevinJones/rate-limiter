# Architecture Decision Records

Each record covers what was decided, the options considered, and what it costs.
Numbered in the order they were made. Status is Accepted unless noted.

---

## ADR-001: Every decision is one atomic Lua script, loaded by SHA

**Context.** Several API replicas share one Redis key per client. A limiter that
reads the count, decides in Python, then writes, lets two replicas both read
"99 of 100" and both admit. That is over-admission, and it gets worse with load.

**Options.**
1. `MULTI/EXEC` with `WATCH`: optimistic, but under contention most transactions
   abort and retry, so the hot key gets the most round trips.
2. Redis-side locking (`SET NX` + release): two extra round trips per request
   and a lock-expiry edge case.
3. **A Lua script per strategy, run with `EVALSHA`.** Redis runs scripts one at a
   time, so read-decide-write happens in one step.

**Decision.** Option 3. Scripts are registered with `SCRIPT LOAD` and cached by
SHA. If Redis answers `NOSCRIPT` (restart, failover, `SCRIPT FLUSH`), the backend
reloads once and retries. This shows up in `rate_limit_script_reloads_total`.

**Trade-offs.** Scripts block Redis while they run, so they stay short and
bounded (O(log n) `ZSET` work). In Redis Cluster, every key a script touches must
hash to one slot. Each script touches exactly one key, so that already holds.

**Evidence.** `tests/integration/test_redis_real.py` starts 8 OS processes, each
with its own connection pool, which fire 400 concurrent requests at one key with
a limit of 100. The test asserts that exactly 100 are admitted.

---

## ADR-002: Two strategies, selectable at runtime

**Context.** Different endpoints want different shapes of limit.

| | Sliding-window log (`sliding_window`) | Token bucket (`token_bucket`) |
|---|---|---|
| Redis type | `ZSET`, one member per admitted request | `HASH {tokens, ts}` |
| Memory per key | O(limit) | O(1) |
| Accuracy | Exact: never more than N in any rolling window | Average rate exact; allows a burst of up to N |
| Burst after idle | No | Yes, up to capacity |
| Retry-After | Exact (oldest entry leaves) | Exact (time to the next token) |
| Good for | Strict quotas, billing, abuse limits | Interactive APIs where short bursts are fine |

**Options considered and rejected.**
- *Fixed window:* the cheapest, but it allows 2N at a window boundary.
- *Sliding-window counter (two buckets):* O(1), but approximate, and it can
  over-admit by up to about one window's worth during skewed traffic.

**Decision.** Ship both, toggled by `RATE_LIMIT_STRATEGY`. The strategy is part
of the Redis key (`ratelimit:<strategy>:<client>`), so switching on a live Redis
never reads a `ZSET` as a `HASH` (`WRONGTYPE`).

**Trade-off.** The sliding-window log costs memory that grows with the limit. At
`limit=10_000` per client, the hot keys are big `ZSET`s. Use the token bucket
for large limits.

---

## ADR-003: Use the Redis clock, not the worker clock

**Context.** If each replica passes its own `time.time()`, skew between hosts
moves the window. A replica that is 2 s behind can admit requests that another
replica already counts as inside the window.

**Decision.** By default the scripts call `redis.call('TIME')`, so one clock
decides for the whole fleet. Tests pass an explicit time (`now_ms`) so they are
deterministic. `RedisBackend(use_server_time=False)` exists for Redis-compatible
servers without `TIME` in scripts.

**Trade-off.** Since Redis 5, scripts are replicated by effects, so a
non-deterministic `TIME` call is fine. On a Redis older than 5 it would be refused.

---

## ADR-004: Circuit breaker with an explicit failure mode

**Context.** When Redis is down, every request would wait for a timeout, and the
limiter would turn a Redis outage into a full API outage.

**Options.**
1. Let errors propagate (500s): the worst of both.
2. Always fail open: the API stays up but is unprotected.
3. Always fail closed: protected, but a Redis blip takes the API down.
4. **Breaker plus configurable mode.**

**Decision.** Option 4. Each backend call has a timeout (`RATE_LIMIT_BACKEND_TIMEOUT`,
default 250 ms). The breaker opens when at least `RATE_LIMIT_BREAKER_FAILURE_RATE`
(default 50%) of the calls in the last `RATE_LIMIT_BREAKER_WINDOW` seconds (default
10) failed, once at least `RATE_LIMIT_BREAKER_MIN_CALLS` (default 20) were made.
Below that volume, `RATE_LIMIT_BREAKER_CONSECUTIVE_FAILURES` (default 5) failures
in a row also open it (ADR-014).
Then the backend is not called at all for `RATE_LIMIT_BREAKER_RESET` seconds.
After that, one trial request decides whether it closes again, and a successful
trial starts from a clean window. Only that trial can close it: a request that
was admitted before the breaker opened and succeeds afterwards is ignored. While degraded:
- `RATE_LIMIT_FAILURE_MODE=open` allows the request and marks it `x-ratelimit-degraded: fail-open`.
- `RATE_LIMIT_FAILURE_MODE=closed` returns `503` problem+json with a `Retry-After` equal to the breaker reset.

Every fallback increments `rate_limit_fallback_total{reason,mode}`.
`rate_limit_circuit_state` shows the breaker state, `rate_limit_circuit_opens_total`
counts openings, and `rate_limit_backend_errors_total{error}` counts failures by type.

*Amended (ADR-013):* the first version opened after 5 *consecutive* failures.
That policy was replaced after a CI benchmark showed it opening on healthy Redis.

**Trade-off.** The breaker is per process, not shared, so each replica discovers
the outage on its own (up to min_calls × replicas slow calls). Sharing breaker
state would need the very dependency that is down.

---

## ADR-005: Liveness and readiness are different questions

`/healthz` answers "is the process alive" and never touches Redis. If Redis
failed liveness, the orchestrator would restart every replica during a Redis
outage, which fixes nothing. `/readyz` PINGs Redis with the same timeout and
returns 503 problem+json when it can't. That takes the replica out of rotation
in fail-closed setups. `/health` remains as an alias for the demo dashboard.

---

## ADR-006: Graceful shutdown comes from uvicorn; the image's job is not to break it

Uvicorn already handles `SIGTERM`/`SIGINT`: it stops accepting, waits for
in-flight requests (up to `--timeout-graceful-shutdown`), then runs the lifespan
shutdown, where the app closes the Redis pool and flushes spans. The Dockerfile
uses the exec form, so uvicorn is PID 1 and actually receives the signal. A shell
wrapper would swallow it. `stop_grace_period: 15s` in compose is longer than the
10 s drain.

Proof: `tests/test_shutdown.py` starts a real uvicorn process, signals it in the
middle of a 1.5 s request, and asserts that the request returns 200 and that
shutdown completes. CI also stops the built container and checks its logs.

---

## ADR-007: Observability: Prometheus pull, OTLP traces, JSON logs, one correlation ID

- **Metrics:** `prometheus_client` with RED metrics (`http_requests_total`,
  `http_request_duration_seconds`, labelled by route *template* to bound
  cardinality), plus limiter metrics (`rate_limit_requests_total{decision,strategy}`,
  `rate_limit_redis_latency_seconds`, `rate_limit_check_duration_seconds`,
  `rate_limit_fallback_total`). Buckets start at 100 µs because the limiter's
  overhead is the number that matters.
- **One worker per container; scale with replicas.** Prometheus finds replicas
  through Docker DNS (`dns_sd_configs`). Several uvicorn workers in one container
  would need `prometheus_client` multiprocess mode, which has its own trade-offs
  (no Gauges of certain kinds, and a shared directory).
- **Tracing:** OpenTelemetry server spans (FastAPI instrumentation), plus
  `rate_limit.check` and `redis.evalsha` child spans. Export is OTLP/HTTP and is
  on only when `OTEL_EXPORTER_OTLP_ENDPOINT` is set (Jaeger in compose).
- **Logs:** one JSON line per request with `request_id` (`X-Request-ID`, accepted
  from the caller only if it matches `[A-Za-z0-9._-]{1,128}` so it can't inject
  into logs), `trace_id`, status and `duration_ms`.

**Trade-off.** `/metrics` is unauthenticated and unthrottled, so it is **off by
default**. It exists only when `METRICS_ENABLED=true`, which compose and CI set,
because there the port is private (bound to `127.0.0.1`, scraped over the
Docker network). The public Vercel demo leaves it unset, so `/metrics` returns
404 there. A deployment that needs it in public should serve it on a separate
port or behind the ingress, not just switch the flag on.

---

## ADR-008: Real Redis in tests, with an honest split

- **Unit tests** run the real Lua scripts on `fakeredis` (it embeds Lua through
  `lupa`). That makes them fast enough to run on every save, and they cover the
  script logic, `NOSCRIPT` reload, and Redis `TIME`.
- **Integration tests** (`tests/integration`) use Testcontainers with `redis:7.4-alpine`.
  They run in CI with `REQUIRE_DOCKER=1`, which turns "Docker missing" from a
  skip into a failure, so CI can't pass without running them.
- Breaker and timeout tests use a backend wrapper that really raises
  `redis.ConnectionError`, plus a real connection-refused port. Nothing is
  patched inside redis-py.

---

## ADR-009: Benchmarks run in CI, not on a laptop

**Context.** The development laptop has no Docker. A laptop benchmark is also
not reproducible by anyone else.

**Decision.** The `benchmark` CI job brings up the compose stack (2 API
replicas, Redis, Prometheus, Grafana, Jaeger) and runs k6 with 500 VUs on the
same Docker network. It publishes the results, the runner specs and the commit
SHA to the job summary and to an artifact. The README quotes those numbers and
links the run.

**Trade-off.** GitHub-hosted runners are shared, 4-vCPU VMs that run k6, the API
and Redis on the same host, so absolute numbers are pessimistic and noisy
between runs. The correctness result (the hot key admits exactly the limit)
doesn't depend on hardware.

---

## ADR-010: Clients don't choose their own identity

**Context.** The limiter is only as good as its key. The first version keyed on
any `X-API-Key` the caller sent, else the first `X-Forwarded-For` hop, else the
socket IP. Both headers are written by the client, so a caller could send a fresh
random key (or a fresh fake IP) with every request and never be throttled.

**Options.**
1. Trust the headers. That's the bypass above.
2. Ignore both headers and always use the socket IP. That's safe, but behind any
   proxy every user shares the proxy's bucket, and real API keys get no bucket
   of their own.
3. **Trust each header only from a source that can vouch for it.**

**Decision.** Option 3:
- **API keys:** only values listed in `RATE_LIMIT_API_KEYS` (comma-separated) get
  their own bucket. An unlisted or missing key falls back to the client IP. It is
  not rejected, because the limiter limits and doesn't authenticate, but it can't
  buy a fresh bucket either.
- **`X-Forwarded-For`:** honoured only when the socket peer is inside
  `TRUSTED_PROXIES` (IPs or CIDRs; empty means never). The header is then read
  right to left, and the first hop that isn't itself a trusted proxy is the
  client. Hops further left were written by the client, so they are never used.

**Trade-offs.**
- Keys live in an env var, so adding a customer means a restart or redeploy. A
  real multi-tenant service would look keys up in a store (or verify a signed
  token) instead. That's out of scope here.
- On the Vercel demo the proxy addresses aren't a fixed list, so
  `TRUSTED_PROXIES` stays empty, and without keys every visitor shares the bucket
  of the edge address the function sees.
- **Public demo keys** fix that for the demo. `RATE_LIMIT_DEMO_KEYS=N` (default
  0, off) adds `demo-1` .. `demo-N` to the allow-list, and `/api/config` reports
  N. The dashboard picks one at random per visitor, keeps it in `localStorage`,
  and sends it as `X-API-Key`. These keys are public, since anyone can read the
  page's JS. A single shared demo key would just recreate one shared bucket, so
  a pool spreads visitors out. The cost is that a deliberate abuser can cycle
  through the whole pool, so abuse is capped at N x limit per window, not at one
  limit. That's acceptable for a demo and wrong for paid keys, which is why it's
  off unless set.
- The k6 benchmark sends `bench-hot` and `bench-tenant-1..500`, which CI puts in
  the allow-list. Without them, every VU would collapse into k6's single IP bucket.

**Evidence.** `tests/test_identity.py`: random keys are limited by IP, listed keys
get their own bucket, `X-Forwarded-For` is ignored from an untrusted peer and used
from a trusted one, and spoofed left-hand hops are ignored.

---

## ADR-011: A blocking Redis pool, so load queues instead of failing open

**Context.** redis-py's default asyncio `ConnectionPool` holds at most 100
connections and *raises* `MaxConnectionsError` on the 101st concurrent command.
It doesn't wait. In the first k6 runs each replica had about 250 requests in
flight, so the excess failed instantly. Five consecutive failures opened the
breaker (ADR-004), and the limiter failed open on traffic Redis could easily
have served.

**Decision.** `BlockingConnectionPool` sized by `REDIS_MAX_CONNECTIONS` (default
64). Callers past the cap wait for a free connection, still bounded by the
limiter's backend timeout.

**Evidence.** `test_app_redis_backend_survives_more_concurrency_than_pool_size`
sends 300 concurrent checks through `create_app`'s real Redis client against a
Testcontainers Redis. Before the fix it failed in CI: "200 of 300 fell back
instead of reaching Redis". After the fix it passes.

---

## ADR-012: Shed load at the door, by in-flight requests

**Context.** With the pool fixed, k6 still failed (CI run 48474841444). 500
closed-loop VUs against 2 single-process replicas saturate the CPU. At about
230 ms of queueing per request, the 250 ms backend timeout fired because of
the API's own event-loop backlog, not because Redis was slow. The breaker
opened and the limiter switched itself off precisely under load.

**Options.**
1. Raise the timeout. That hides the backlog, and every request keeps getting slower.
2. Stop counting deadline expiry toward the breaker. Then a really slow Redis is never detected.
3. Add think time to k6. That changes the question instead of answering it.
4. **Shed load:** refuse work the process can't do in time, cheaply and early.

**Decision.** Option 4. `LoadShedMiddleware` sits outside the limiter. Past
`MAX_IN_FLIGHT` requests in flight it answers `503`, `Retry-After: 1`,
`X-Load-Shed: 1` (problem+json), before any limiter or Redis work.
*Amended (ADR-014):* it first sat outside the request-context layer too, which
left shed responses out of the access log and the RED metrics.
Health probes are exempt. It's off by default (`0`). The value is sized from
measured CPU, not guessed: a replica serves about 450 req/s on one core (about
2.2 ms of CPU per request), so a newly admitted request can queue behind about
`MAX_IN_FLIGHT x 2.2 ms` of work. Compose first used 64 (about 140 ms of queue,
plus shed traffic). That came too close to the 250 ms backend timeout: after
ADR-013 the breaker no longer opened, but single calls still timed out at
peaks and leaked degraded responses (317 and 1,336 in two of three runs).
Compose now uses 16 (about 35 ms), which also stays below
`REDIS_MAX_CONNECTIONS`, so an admitted request never waits for a connection. Shed requests count in `http_requests_shed_total`.

uvicorn's own `--limit-concurrency` was rejected: it counts open *connections*,
and a client with many keep-alive connections (k6, any connection-pooling proxy)
keeps it tripped, so every request would be refused.

**Benchmark accounting.** k6 counts `503 + X-Load-Shed` as `shed_responses` and
reports it per scenario next to served requests. It isn't folded into
"unexpected": refusing work at capacity is the designed behaviour, and hiding it
would overstate throughput. The correctness gates are unchanged: the hot key
must admit exactly the limit, there must be zero degraded responses, and any
other non-200/429 status fails the run.

**Client model.** The first run with shedding passed (48489113286: hot key
admitted exactly 1000, 0 degraded), and the next failed with the same code
(48489604677: 2,148 degraded). k6 retried shed requests instantly, ignoring
`Retry-After`, and each retry still costs HTTP parsing plus an OTel server span.
That retry storm kept the CPU saturated and the p99 near the 250 ms timeout. Real
clients honour `Retry-After`, so the k6 VUs now sleep for it after a shed 503.
They don't sleep after a 429: the hot-key VUs keep hammering the limit, because
that contention is what the test measures. The server and the gates are unchanged.

**Trade-off.** Under overload some clients get 503 instead of a slow 200 or 429.
That's the point: a fast, honest refusal they can retry, instead of a limiter
that silently stops limiting.

---

## ADR-013: The breaker judges a failure rate, not consecutive failures

**Context.** With shedding in place (ADR-012), the k6 job still failed about
half the time with identical code. A diagnostics run (48497623070, attempt 2)
added the evidence: 34,792 of 35,428 fallbacks had reason `breaker_open`, and
only 636 were real backend errors, all `TimeoutError`. The breaker opened **50
times** in 30 s while the Redis container sat at 3% CPU (5% max). The API
replicas peaked at 98-99% of their single core. A short event-loop stall times
out every in-flight call at once (up to `MAX_IN_FLIGHT` = 64). "5 consecutive
failures" read each stall as an outage, even though only about 1.6% of calls
failed, and each opening then failed open for 5 s.

**Options.**
1. Raise the timeout. The stall still times out a burst, just less often.
2. Fewer VUs or less shedding. That tunes the benchmark around the bug instead of fixing it.
3. Fail closed in the benchmark. That measures 503s instead of the limiter, and
   it's the wrong default for this demo.
4. **A failure-rate breaker**, as resilience4j and Hystrix use.

**Decision.** Option 4 (see ADR-004 for the parameters). In the failing run, 64
failures in a 10 s window of about 13,000 calls is about 0.5%, far below 50%. A
real outage fails 100% of calls and opens the breaker within `min_calls` (20)
calls, like before.

**Trade-off.** If Redis degrades only partly (say 30% of calls fail) the breaker
stays closed, so those requests fall back one by one, each after the full
timeout. A consecutive count would have opened sooner. The rate threshold is a
setting, and 50% is the usual starting point.

---

## ADR-014: Follow-ups from the PR #1 review

**Context.** The final review of PR #1 left nine small findings. None blocked the
merge. This records what changed for each and what was accepted instead.

**Decisions.**

1. *A late success closed an open breaker.* A request admitted while the breaker
   was closed could succeed after it opened and close it again, skipping the
   half-open trial. Successes are now ignored while open.
2. *The breaker never opened below `min_calls`.* At low traffic (under 20 calls
   per 10 s) the rate rule can't judge, so a dead Redis cost every request the full
   250 ms timeout. Below `min_calls`, 5 consecutive failures now open it. At volume
   the rate rule decides alone, so ADR-013's correlated-timeout burst still doesn't
   open it.
3. *`RATE_LIMIT_DEMO_KEYS` was unbounded.* It's now 0 to 1000; anything else fails
   at startup instead of building a huge set.
4. *Shed 503s were invisible to the RED metrics and the access log.* The
   request-context middleware is now outermost, so every response, including
   shed ones, gets `X-Request-ID`, an access-log line and a `http_requests_total`
   sample. The cost is one ID and one log line per shed request; the limiter and
   Redis are still skipped.
5. *429s and shed 503s were labelled `route="unmatched"`.* They're answered before
   the router sets the route, so the template is now matched from the app's routes.
   Unknown paths stay `unmatched`, which keeps cardinality bounded.
6. *Unhandled errors lost `X-Request-ID`.* Starlette's error middleware sits outside
   ours and sent the 500. The request-context layer now logs the exception and answers
   with a problem+json 500 that carries the ID, without the exception text.
7. *The k6 gate assumed sliding window.* A token bucket refills during the run, so
   "exactly LIMIT" would fail a correct limiter. k6 now takes `STRATEGY` and `WINDOW`
   and, for the token bucket, accepts LIMIT up to LIMIT plus the refill for the run
   length plus one second. CI pins `RATE_LIMIT_STRATEGY` and passes it to both. Only
   the sliding-window path runs in CI.
8. *This file moved to `docs/DECISIONS.md`*, next to the rest of the project docs.

**Accepted, not changed.**

9. *A timeout can still consume quota.* When `asyncio.wait_for` gives up, the Lua
   script may already have run in Redis, so the slot is spent even though the
   request got the fallback answer. In fail-open mode the request is allowed anyway.
   In fail-closed mode the client is denied and loses one slot. Avoiding it would need
   an idempotency key per request and a second round trip to refund it, which costs more
   than the slot. It only happens at the timeout boundary, which the breaker and
   shedding exist to keep rare.

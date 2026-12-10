// Load test: 500 VUs split across two scenarios that run at the same time.
//
//   contention    250 VUs, all on ONE key  -> proves no over-admission across replicas
//   multi_tenant  250 VUs, one key per VU  -> throughput and latency with little denial
//
// The contention check depends on the strategy (STRATEGY, default sliding_window):
//   sliding_window  exact. The run (30 s) is shorter than the window (60 s), so a correct
//                   limiter admits exactly LIMIT for the hot key, however many replicas
//                   and connections race for it. More is a race; fewer is a bug too.
//   token_bucket    a range. The bucket starts full (LIMIT) and refills LIMIT per WINDOW,
//                   so the hot key may also get the tokens that refill during the run:
//                   LIMIT <= allowed <= LIMIT + ceil(LIMIT * (run + 1 s) / WINDOW).
//
// Run (inside the compose network, see .github/workflows/ci.yml):
//   k6 run -e BASE_URL=http://api:8000 -e LIMIT=1000 -e WINDOW=60 benchmarks/k6-load-test.js
import http from "k6/http";
import { check, sleep } from "k6";
import { Counter } from "k6/metrics";

const BASE_URL = __ENV.BASE_URL || "http://localhost:8000";
const LIMIT = Number(__ENV.LIMIT || 1000);
const DURATION = __ENV.DURATION || "30s";
const WINDOW = Number(__ENV.WINDOW || 60);
const STRATEGY = __ENV.STRATEGY || "sliding_window";
if (STRATEGY !== "sliding_window" && STRATEGY !== "token_bucket") {
  throw new Error(`STRATEGY must be sliding_window or token_bucket, got ${STRATEGY}`);
}

// "30s", "2m", "1m30s" -> seconds.
function seconds(d) {
  const re = /(\d+(?:\.\d+)?)(ms|s|m|h)/g;
  let total = 0;
  let m;
  while ((m = re.exec(d)) !== null) total += Number(m[1]) * { ms: 0.001, s: 1, m: 60, h: 3600 }[m[2]];
  return total;
}

// Most the hot key may be admitted. The extra second covers requests still in
// flight when the scenario ends.
const HOT_MAX =
  STRATEGY === "token_bucket" ? LIMIT + Math.ceil((LIMIT * (seconds(DURATION) + 1)) / WINDOW) : LIMIT;
// These keys must be in the API's RATE_LIMIT_API_KEYS allow-list: unlisted keys
// are ignored and every VU would share k6's one IP bucket. CI generates the list:
//   bench-hot,bench-tenant-1,...,bench-tenant-500 (k6 numbers VUs 1-500 across both scenarios)
// Use a fresh stack (or wait one window) between runs: the keys are fixed.
const HOT_KEY = "bench-hot";
const OUT_DIR = __ENV.OUT_DIR || ".";

const hotAllowed = new Counter("hot_key_allowed");
const hotDenied = new Counter("hot_key_denied");
const degraded = new Counter("degraded_responses");
const unexpected = new Counter("unexpected_status");
// 503 + X-Load-Shed: the server refused at the door because it was at capacity
// (ADR-012). Counted and reported, not hidden; any other non-200/429 status is
// still unexpected and fails the run.
const shed = new Counter("shed_responses");

export const options = {
  // Each new connection picks a random replica from Docker DNS.
  dns: { ttl: "0", select: "random", policy: "preferIPv4" },
  summaryTrendStats: ["avg", "min", "med", "p(95)", "p(99)", "max"],
  scenarios: {
    contention: {
      executor: "constant-vus",
      vus: 250,
      duration: DURATION,
      exec: "contention",
    },
    multi_tenant: {
      executor: "constant-vus",
      vus: 250,
      duration: DURATION,
      exec: "multiTenant",
    },
  },
  thresholds: {
    // Correctness gates.
    hot_key_allowed: STRATEGY === "token_bucket" ? [`count>=${LIMIT}`, `count<=${HOT_MAX}`] : [`count==${LIMIT}`],
    degraded_responses: ["count==0"],
    unexpected_status: ["count==0"],
    "shed_responses{scenario:contention}": ["count>=0"],
    "shed_responses{scenario:multi_tenant}": ["count>=0"],
    // No latency targets are asserted; these only make k6 report per-scenario series.
    "http_req_duration{scenario:contention}": ["p(99)>=0"],
    "http_req_duration{scenario:multi_tenant}": ["p(99)>=0"],
    "http_reqs{scenario:contention}": ["count>=0"],
    "http_reqs{scenario:multi_tenant}": ["count>=0"],
  },
};

export function setup() {
  for (let i = 0; i < 60; i++) {
    const res = http.get(`${BASE_URL}/readyz`);
    if (res.status === 200) return;
    sleep(1);
  }
  throw new Error("service never became ready");
}

function record(res, isHot) {
  const isShed = res.status === 503 && res.headers["X-Load-Shed"] === "1";
  if (res.headers["X-Ratelimit-Degraded"]) degraded.add(1);
  if (isShed) shed.add(1);
  else if (res.status !== 200 && res.status !== 429) unexpected.add(1);
  if (isHot) {
    if (res.status === 200) hotAllowed.add(1);
    else if (res.status === 429) hotDenied.add(1);
  }
  check(res, { "200, 429 or shed": (r) => r.status === 200 || r.status === 429 || isShed });
  // A well-behaved client honours Retry-After on a shed 503 instead of retrying
  // in a tight loop (ADR-012). 429s are not slept on: the hot-key VUs keep
  // hammering the limit, which is the contention this test exists to create.
  if (isShed) sleep(Number(res.headers["Retry-After"]) || 1);
}

export function contention() {
  const res = http.get(`${BASE_URL}/api/resource`, { headers: { "X-API-Key": HOT_KEY } });
  record(res, true);
}

export function multiTenant() {
  const res = http.get(`${BASE_URL}/api/resource`, {
    headers: { "X-API-Key": `bench-tenant-${__VU}` },
  });
  record(res, false);
}

function metric(data, name) {
  return data.metrics[name] ? data.metrics[name].values : {};
}

function ms(v) {
  return v === undefined ? "n/a" : v.toFixed(2);
}

export function handleSummary(data) {
  const seconds = data.state.testRunDurationMs / 1000;
  const rows = ["contention", "multi_tenant"].map((s) => {
    const d = metric(data, `http_req_duration{scenario:${s}}`);
    const n = metric(data, `http_reqs{scenario:${s}}`).count || 0;
    const shedN = metric(data, `shed_responses{scenario:${s}}`).count || 0;
    const served = n - shedN;
    return `| ${s} | 250 | ${n} | ${served} | ${(served / seconds).toFixed(0)} | ${shedN} | ${ms(d.med)} | ${ms(d["p(95)"])} | ${ms(d["p(99)"])} |`;
  });
  const allowed = metric(data, "hot_key_allowed").count || 0;
  const pass = allowed >= LIMIT && allowed <= HOT_MAX;
  const expected = HOT_MAX === LIMIT ? `exactly ${LIMIT}` : `${LIMIT}..${HOT_MAX}`;
  const denied = metric(data, "hot_key_denied").count || 0;
  const md = [
    "| Scenario | VUs | Requests | Served (200/429) | Served req/s | Shed (503) | p50 ms | p95 ms | p99 ms |",
    "|---|---|---|---|---|---|---|---|---|",
    ...rows,
    "",
    `Hot key (${STRATEGY}): limit ${LIMIT}, allowed ${allowed}, denied ${denied}, ` +
      `degraded ${metric(data, "degraded_responses").count || 0}, ` +
      `unexpected status ${metric(data, "unexpected_status").count || 0}. ` +
      `Result: ${pass ? `PASS (${expected} admitted)` : `FAIL (expected ${expected})`}.`,
    `Run length ${seconds.toFixed(1)} s.`,
    "",
  ].join("\n");
  return {
    stdout: md,
    [`${OUT_DIR}/k6-summary.json`]: JSON.stringify(data, null, 2),
    [`${OUT_DIR}/benchmark.md`]: md,
  };
}

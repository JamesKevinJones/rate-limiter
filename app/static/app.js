const healthEl = document.getElementById("health-status");
const cfgAlgorithm = document.getElementById("cfg-algorithm");
const cfgMax = document.getElementById("cfg-max");
const cfgWindow = document.getElementById("cfg-window");
const form = document.getElementById("tester-form");
const apiKeyInput = document.getElementById("api-key");
const burstInput = document.getElementById("burst-count");
const burstOutput = document.getElementById("burst-output");
const sendBtn = document.getElementById("send-burst");
const resultsBody = document.getElementById("results-body");
const sumAllowed = document.getElementById("sum-allowed");
const sumBlocked = document.getElementById("sum-blocked");

burstInput.addEventListener("input", () => {
  burstOutput.textContent = burstInput.value;
});

async function checkHealth() {
  try {
    const res = await fetch("/health");
    if (!res.ok) throw new Error("unhealthy");
    healthEl.textContent = "Server online";
    healthEl.className = "health-badge health-ok";
  } catch {
    healthEl.textContent = "Server offline";
    healthEl.className = "health-badge health-error";
  }
}

async function loadConfig() {
  try {
    const res = await fetch("/api/config");
    if (!res.ok) return;
    const data = await res.json();
    cfgAlgorithm.textContent = data.algorithm;
    cfgMax.textContent = String(data.max_requests);
    cfgWindow.textContent = `${data.window_seconds}s`;
    assignDemoKey(Number(data.demo_keys) || 0);
  } catch {
    cfgAlgorithm.textContent = "sliding_window";
    cfgMax.textContent = "10";
    cfgWindow.textContent = "60s";
  }
}

// When the server allow-lists demo keys (demo-1..demo-N), give this visitor one
// at random and keep it, so each visitor gets their own bucket instead of
// sharing an IP bucket with everyone behind the same proxy.
const DEMO_KEY_STORAGE = "rate-limiter-demo-key";

function assignDemoKey(poolSize) {
  if (poolSize < 1 || apiKeyInput.value.trim()) return;
  let key = localStorage.getItem(DEMO_KEY_STORAGE);
  const n = key ? Number(key.replace("demo-", "")) : 0;
  if (!(n >= 1 && n <= poolSize)) {
    key = `demo-${1 + Math.floor(Math.random() * poolSize)}`;
    localStorage.setItem(DEMO_KEY_STORAGE, key);
  }
  apiKeyInput.value = key;
}

function buildHeaders() {
  const headers = {};
  const apiKey = apiKeyInput.value.trim();
  if (apiKey) headers["X-API-Key"] = apiKey;
  return headers;
}

async function sendOneRequest(index) {
  const started = performance.now();
  const headers = buildHeaders();

  try {
    const res = await fetch("/api/resource", { headers });
    const elapsed = Math.round(performance.now() - started);
    return {
      index,
      status: res.status,
      remaining: res.headers.get("x-ratelimit-remaining") ?? "—",
      retryAfter: res.headers.get("retry-after") ?? "—",
      elapsed,
    };
  } catch {
    return {
      index,
      status: 0,
      remaining: "—",
      retryAfter: "—",
      elapsed: Math.round(performance.now() - started),
    };
  }
}

function renderResults(results) {
  resultsBody.innerHTML = "";

  let allowed = 0;
  let blocked = 0;

  for (const row of results) {
    if (row.status === 200) allowed += 1;
    if (row.status === 429) blocked += 1;

    const tr = document.createElement("tr");
    const statusClass = row.status === 200 ? "status-200" : row.status === 429 ? "status-429" : "";
    tr.innerHTML = `
      <td>${row.index}</td>
      <td><span class="status-badge ${statusClass}">${row.status || "ERR"}</span></td>
      <td>${row.remaining}</td>
      <td>${row.retryAfter}</td>
      <td>${row.elapsed} ms</td>
    `;
    resultsBody.appendChild(tr);
  }

  sumAllowed.textContent = String(allowed);
  sumBlocked.textContent = String(blocked);
}

form.addEventListener("submit", async (event) => {
  event.preventDefault();
  sendBtn.disabled = true;
  sendBtn.textContent = "Sending…";

  const count = Number(burstInput.value);
  const tasks = Array.from({ length: count }, (_, i) => sendOneRequest(i + 1));
  const results = await Promise.all(tasks);

  renderResults(results);
  sendBtn.disabled = false;
  sendBtn.textContent = "Send burst";
});

checkHealth();
loadConfig();
setInterval(checkHealth, 30000);

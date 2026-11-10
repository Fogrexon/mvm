#!/usr/bin/env bash
# panel_scale_smoke.sh — scale smoke test for the PatternFly-style mvm panel.
#
# Demo mode only: it starts a throwaway mvm-panel on port 8791 (never touching
# mvm-panel.service on 8790, mvm-api, or any real container) and drives
# headless Chromium over CDP. Size comes from `?demo=<N>`, which is generated
# client-side; the panel never calls a write endpoint in that mode.
#
# Usage:  tests/panel_scale_smoke.sh
# Requires: python3, chromium (or chromium-browser), node >= 22, curl.
# Exit: 0 when every check passes, 1 otherwise.

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PANEL_PORT="${PANEL_PORT:-8791}"
CDP_PORT="${CDP_PORT:-9333}"
DEMO_COUNT="${DEMO_COUNT:-200}"
PANEL_URL="http://127.0.0.1:${PANEL_PORT}"
WORK_DIR="$(mktemp -d /tmp/mvm-panel-smoke.XXXXXX)"
PANEL_PID=""
CHROME_PID=""

log() { printf '%s\n' "$*"; }
fail() { printf 'FAIL: %s\n' "$*" >&2; exit 1; }

cleanup() {
  if [[ -n "$CHROME_PID" ]]; then
    # Chromium forks; kill the browser and any child using our temp profile.
    kill "$CHROME_PID" 2>/dev/null || true
    pkill -f -- "--user-data-dir=${WORK_DIR}/chrome" 2>/dev/null || true
    wait "$CHROME_PID" 2>/dev/null || true
    sleep 0.5
  fi
  if [[ -n "$PANEL_PID" ]] && kill -0 "$PANEL_PID" 2>/dev/null; then
    kill "$PANEL_PID" 2>/dev/null || true
    wait "$PANEL_PID" 2>/dev/null || true
  fi
  rm -rf "$WORK_DIR" 2>/dev/null || true
}
trap cleanup EXIT INT TERM

# -- preflight ---------------------------------------------------------------
command -v python3 >/dev/null || fail "python3 is required"
command -v node >/dev/null || fail "node >= 22 is required"
command -v curl >/dev/null || fail "curl is required"
CHROMIUM="$(command -v chromium || command -v chromium-browser || command -v google-chrome || true)"
[[ -n "$CHROMIUM" ]] || fail "chromium/chrome is required"
node -e 'if (typeof WebSocket === "undefined") process.exit(1)' \
  || fail "node >= 22 is required (global WebSocket)"
[[ -f "$REPO_ROOT/web/index.html" ]] || fail "web/index.html not found under $REPO_ROOT"

# -- panel (reuse a panel already on the port, otherwise start a throwaway) --
if curl -sf "${PANEL_URL}/healthz" >/dev/null 2>&1; then
  log "using panel already listening on ${PANEL_URL}"
else
  log "starting test panel on ${PANEL_URL} (root: $REPO_ROOT/web)"
  ( cd "$REPO_ROOT" && sudo python3 -m mvm.panel --port "$PANEL_PORT" --root "$REPO_ROOT/web" ) \
    >"$WORK_DIR/panel.log" 2>&1 &
  PANEL_PID=$!
  for _ in $(seq 1 40); do
    if curl -sf "${PANEL_URL}/healthz" >/dev/null 2>&1; then break; fi
    sleep 0.5
  done
  curl -sf "${PANEL_URL}/healthz" >/dev/null 2>&1 || {
    cat "$WORK_DIR/panel.log" >&2 || true
    fail "test panel did not start on ${PANEL_PORT}"
  }
fi

# -- headless chromium -------------------------------------------------------
find_free_port() {
  local port="$1"
  for _ in $(seq 1 40); do
    if ! curl -sf "http://127.0.0.1:${port}/json/version" >/dev/null 2>&1; then
      printf '%s' "$port"
      return 0
    fi
    port=$((port + 1))
  done
  return 1
}
CDP_PORT="$(find_free_port "$CDP_PORT")" || fail "no free CDP port near 9333"

"$CHROMIUM" --headless=new --no-sandbox --disable-gpu --disable-dev-shm-usage \
  --remote-debugging-port="$CDP_PORT" --remote-allow-origins='*' \
  --user-data-dir="$WORK_DIR/chrome" about:blank \
  >"$WORK_DIR/chrome.log" 2>&1 &
CHROME_PID=$!
for _ in $(seq 1 40); do
  if curl -sf "http://127.0.0.1:${CDP_PORT}/json/version" >/dev/null 2>&1; then break; fi
  sleep 0.5
done
curl -sf "http://127.0.0.1:${CDP_PORT}/json/version" >/dev/null 2>&1 || {
  cat "$WORK_DIR/chrome.log" >&2 || true
  fail "headless chromium did not expose CDP on ${CDP_PORT}"
}

# -- driver ------------------------------------------------------------------
cat > "$WORK_DIR/driver.mjs" <<'NODE'
const CDP_PORT = Number(process.env.CDP_PORT || 9333);
const PANEL = process.env.PANEL_URL;
const DEMO = Number(process.env.DEMO_COUNT || 200);

const results = [];
function check(name, pass, detail = "") {
  results.push({ name, pass: Boolean(pass) });
  console.log(`${pass ? "PASS" : "FAIL"}  ${name}${detail ? ` — ${detail}` : ""}`);
}

async function connect() {
  const version = await (await fetch(`http://127.0.0.1:${CDP_PORT}/json/version`)).json();
  const ws = new WebSocket(version.webSocketDebuggerUrl);
  await new Promise((resolve, reject) => {
    ws.addEventListener("open", resolve, { once: true });
    ws.addEventListener("error", reject, { once: true });
  });
  let nextId = 1;
  const pending = new Map();
  const consoleErrors = [];
  const exceptions = [];
  const requests = [];
  ws.addEventListener("message", (event) => {
    const msg = JSON.parse(event.data);
    if (msg.id && pending.has(msg.id)) {
      const { resolve, reject } = pending.get(msg.id);
      pending.delete(msg.id);
      if (msg.error) reject(new Error(msg.error.message));
      else resolve(msg.result);
      return;
    }
    if (msg.method === "Runtime.consoleAPICalled" && msg.params.type === "error") {
      consoleErrors.push((msg.params.args || []).map((a) => a.value ?? a.description ?? "").join(" "));
    }
    if (msg.method === "Runtime.exceptionThrown") {
      exceptions.push(msg.params.exceptionDetails?.exception?.description || msg.params.exceptionDetails?.text);
    }
    if (msg.method === "Network.requestWillBeSent") {
      requests.push({ url: msg.params.request.url, method: msg.params.request.method });
    }
  });
  const send = (method, params = {}, sessionId) => {
    const id = nextId++;
    const payload = { id, method, params };
    if (sessionId) payload.sessionId = sessionId;
    ws.send(JSON.stringify(payload));
    return new Promise((resolve, reject) => pending.set(id, { resolve, reject }));
  };
  const { targetId } = await send("Target.createTarget", { url: "about:blank" });
  const { sessionId } = await send("Target.attachToTarget", { targetId, flatten: true });
  const s = (method, params = {}) => send(method, params, sessionId);
  await s("Runtime.enable");
  await s("Page.enable");
  await s("Network.enable");
  await s("Network.setCacheDisabled", { cacheDisabled: true });
  await s("Emulation.setDeviceMetricsOverride", { width: 1440, height: 900, deviceScaleFactor: 1, mobile: false });
  return {
    s, consoleErrors, exceptions, requests,
    async goto(url, waitMs = 3200) {
      await s("Page.navigate", { url });
      await new Promise((r) => setTimeout(r, waitMs));
    },
    async eval(expression) {
      const res = await s("Runtime.evaluate", { expression, awaitPromise: true, returnByValue: true, userGesture: true });
      if (res.exceptionDetails) throw new Error(res.exceptionDetails.exception?.description || res.exceptionDetails.text);
      return res.result.value;
    },
    close() { try { send("Target.closeTarget", { targetId }); } catch (_e) {} ws.close(); },
  };
}

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const browser = await connect();
try {
  // Fresh defaults: a reused browser profile could carry a previous sort/filter.
  await browser.goto(`${PANEL}/#/instances`, 1200);
  await browser.eval(`localStorage.clear()`);
  await browser.goto(`${PANEL}/?demo=${DEMO}#/instances`, 3200);

  const initial = await browser.eval(`(() => ({
    demo: window.__mvmDemoPanel?.metrics().count ?? null,
    rows: document.querySelectorAll('.pf-table-row').length,
    domTrs: document.querySelectorAll('.pf-table tbody tr').length,
    perPage: Number(document.querySelector('.pf-pagination-select').value),
    pagination: document.querySelector('.pf-pagination-total').textContent,
    banner: document.querySelector('.pf-alert .pf-alert-title')?.textContent,
    summary: document.querySelector('[data-slot="instance-summary"]').textContent,
    sort: [...document.querySelectorAll('.pf-table thead th')].find((t) => ['ascending','descending'].includes(t.getAttribute('aria-sort')))?.getAttribute('aria-sort'),
    tableSemantics: !!document.querySelector('.pf-table th[scope="col"]') && !!document.querySelector('.pf-table th[scope="row"]'),
  }))()`);
  check(`?demo=${DEMO} renders without console errors`, browser.consoleErrors.length === 0 && browser.exceptions.length === 0,
    JSON.stringify([...browser.consoleErrors, ...browser.exceptions]));
  check("demo banner and synthetic data", initial.demo === DEMO && initial.rows > 0 && String(initial.banner).includes("Demo mode"));
  const parsedTotal = Number((initial.pagination.match(/of ([\d,]+)/) || [])[1]?.replace(/,/g, "") || 0);
  check("pagination bounds the DOM", initial.rows <= initial.perPage + 2 && parsedTotal === DEMO,
    `rows=${initial.rows} perPage=${initial.perPage} "${initial.pagination}"`);
  check("table semantics (th scope col/row)", initial.tableSemantics && initial.sort === "ascending");

  // sorting: click Status twice -> ascending then descending
  const sort = await browser.eval(`(() => {
    const th = [...document.querySelectorAll('.pf-table thead th')].find((t) => t.textContent.includes('Status'));
    th.querySelector('[data-sort]').click();
    const first = th.getAttribute('aria-sort');
    th.querySelector('[data-sort]').click();
    return { first, second: th.getAttribute('aria-sort') };
  })()`);
  check("sortable header cycles asc → desc", sort.first === "ascending" && sort.second === "descending", JSON.stringify(sort));

  // filtering + chips
  const filter = await browser.eval(`(() => {
    const state = document.querySelector('#instance-filter');
    state.value = 'running';
    state.dispatchEvent(new Event('change', { bubbles: true }));
    const chip = document.querySelector('.pf-chip')?.textContent || '';
    const input = document.querySelector('#instance-search');
    input.value = 'demo-01';
    input.dispatchEvent(new Event('input', { bubbles: true }));
    return new Promise((resolve) => setTimeout(() => resolve({
      chip,
      chips: document.querySelectorAll('.pf-chip').length,
      rows: [...document.querySelectorAll('.pf-table-row')].map((r) => r.dataset.key),
    }), 120));
  })()`);
  check("state filter + search + chips", filter.chip.includes("running") && filter.chips === 2 && filter.rows.length > 0 && filter.rows.every((n) => n.startsWith("demo-01")), JSON.stringify(filter));

  await browser.eval(`(() => {
    document.querySelector('#instance-search').value = '';
    document.querySelector('#instance-search').dispatchEvent(new Event('input', { bubbles: true }));
    const state = document.querySelector('#instance-filter');
    state.value = 'all';
    state.dispatchEvent(new Event('change', { bubbles: true }));
    const group = document.querySelector('#instance-group');
    group.value = 'provider';
    group.dispatchEvent(new Event('change', { bubbles: true }));
  })()`);

  // grouping
  const grouping = await browser.eval(`(() => ({
    headers: [...document.querySelectorAll('.pf-table-group-row')].map((r) => r.textContent.replace(/\\s+/g, ' ').trim()),
    rows: document.querySelectorAll('.pf-table-row').length,
  }))()`);
  check("group-by provider shows counts", grouping.headers.length >= 1 && /total/.test(grouping.headers[0]) && grouping.rows > 0, JSON.stringify(grouping));

  await browser.eval(`(() => {
    const group = document.querySelector('#instance-group');
    group.value = 'none';
    group.dispatchEvent(new Event('change', { bubbles: true }));
  })()`);

  // bulk selection: page and all filtered
  const selection = await browser.eval(`(() => {
    document.querySelector('.head-check').click();
    const pageChecked = document.querySelectorAll('.row-check:checked').length;
    const pageRows = document.querySelectorAll('.pf-table-row').length;
    document.querySelector('#instance-bulk').click();
    const items = [...document.querySelectorAll('.pf-menu-item')].map((b) => b.textContent.trim());
    document.querySelectorAll('.pf-menu-item')[1].click();
    return {
      pageChecked, pageRows, items,
      bar: document.querySelector('[data-slot="selection-bar"]').textContent.replace(/\\s+/g, ' ').trim(),
    };
  })()`);
  check("bulk select page then all filtered", selection.pageChecked === selection.pageRows && selection.bar.includes(`${DEMO} instances selected`) && selection.items.length >= 3, JSON.stringify(selection));

  // demo write guard — no request may leave the page, no progress dialog
  const before = browser.requests.length;
  const guard = await browser.eval(`(async () => {
    document.querySelector('[data-bulk="destroy"]').click();
    await new Promise((r) => setTimeout(r, 250));
    return {
      toasts: [...document.querySelectorAll('.toast-title')].map((t) => t.textContent),
      modal: !!document.querySelector('.modal'),
      progress: !!document.querySelector('.bulk-list'),
    };
  })()`);
  const writes = browser.requests
    .slice(before)
    .filter((req) => /\/api\/instances/.test(req.url) && req.method !== "GET")
    .map((req) => `${req.method} ${req.url}`);
  check("bulk destroy is inert in demo mode", guard.toasts.some((t) => t.includes("writes are disabled")) && !guard.modal && !guard.progress && writes.length === 0,
    JSON.stringify({ guard, writes }));

  // keyboard
  const keyboard = await browser.eval(`(async () => {
    document.querySelector('[data-bulk="clear"]')?.click();
    document.dispatchEvent(new KeyboardEvent('keydown', { key: '/', bubbles: true }));
    const searchFocused = document.activeElement === document.querySelector('#instance-search');
    document.activeElement.blur();
    const expected = [...document.querySelectorAll('.pf-table-row')].slice(0, 2).map((r) => r.dataset.key);
    document.dispatchEvent(new KeyboardEvent('keydown', { key: 'j', bubbles: true }));
    const f1 = document.querySelector('.pf-table-row.is-focused')?.dataset.key;
    document.dispatchEvent(new KeyboardEvent('keydown', { key: ' ', bubbles: true }));
    const selected = document.querySelectorAll('.row-check:checked').length;
    document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true }));
    const expanded = !!document.querySelector('.pf-table-expand-row');
    document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));
    return { searchFocused, f1, expected, selected, expanded, cleared: document.querySelectorAll('.row-check:checked').length };
  })()`);
  check("keyboard: / j space enter esc", keyboard.searchFocused && keyboard.f1 === keyboard.expected[0] && keyboard.selected === 1 && keyboard.expanded && keyboard.cleared === 0, JSON.stringify(keyboard));

  // timing
  const timing = await browser.eval(`(() => {
    const steady = [];
    for (let i = 0; i < 20; i++) { const t = performance.now(); window.__mvmDemoPanel.update(); steady.push(performance.now() - t); }
    steady.sort((a, b) => a - b);
    const th = [...document.querySelectorAll('.pf-table thead th')].find((t) => t.textContent.includes('Instance'));
    const rebuild = [];
    for (let i = 0; i < 20; i++) { const t = performance.now(); th.querySelector('[data-sort]').click(); rebuild.push(performance.now() - t); }
    rebuild.sort((a, b) => a - b);
    return {
      steadyMedian: +steady[10].toFixed(2), steadyP95: +steady[18].toFixed(2),
      rebuildMedian: +rebuild[10].toFixed(2), rebuildP95: +rebuild[18].toFixed(2),
      rows: document.querySelectorAll('.pf-table-row').length,
    };
  })()`);
  check("update stays under 16 ms", timing.steadyMedian < 16 && timing.rebuildMedian < 16 && timing.rows <= 22, JSON.stringify(timing));

  const external = browser.requests
    .filter((req) => !req.url.startsWith(PANEL) && !req.url.startsWith("data:") && !req.url.startsWith("blob:"))
    .map((req) => req.url);
  check("no external network requests", external.length === 0, JSON.stringify(external.slice(0, 3)));

  const errors = [...browser.consoleErrors, ...browser.exceptions];
  check("no console errors at the end", errors.length === 0, JSON.stringify(errors));

  const failed = results.filter((r) => !r.pass);
  console.log(`\n${results.length - failed.length}/${results.length} checks passed`);
  console.log(`demo=${DEMO} domRows=${timing.rows} steadyMedian=${timing.steadyMedian}ms rebuildMedian=${timing.rebuildMedian}ms`);
  if (failed.length) process.exit(1);
} finally {
  browser.close();
}
NODE

log "running demo=${DEMO_COUNT} checks against ${PANEL_URL}"
set +e
CDP_PORT="$CDP_PORT" PANEL_URL="$PANEL_URL" DEMO_COUNT="$DEMO_COUNT" node "$WORK_DIR/driver.mjs"
STATUS=$?
set -e
if [[ $STATUS -ne 0 ]]; then
  fail "panel scale smoke test failed (see checks above)"
fi
log "panel scale smoke test passed"

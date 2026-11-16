/*
 * Panel shell: hash router, adaptive poll loop, masthead/footer chrome and the
 * one place where data is fetched and pushed into `store.state`.
 *
 * Polling contract:
 *   - a fast 2.5 s tick refreshes the cheap, volatile endpoints only
 *     (instances, health);
 *   - expensive Proxmox-backed endpoints (nodes, gpus, guests, profiles,
 *     volumes) declare a `maxAgeMs` and are refreshed at most that often
 *     (15–30 s), or immediately on a manual refresh;
 *   - per-endpoint in-flight guards coalesce: a slow request can never queue
 *     a second copy of itself;
 *   - the whole loop stops while `document.hidden`, and the manual refresh
 *     button forces a full refresh of the active view plus providers.
 */

import * as api from "./api.js";
import { state, setRefreshHandler, markError, clearError } from "./store.js";
import { el, toast } from "./ui.js";
import { relTime, setText } from "./format.js";
import { demoProviders, isDemo } from "./demo.js";
import { overviewView } from "./views/overview.js";
import { cpuView } from "./views/cpu.js";
import { instancesView } from "./views/instances.js";
import { volumesView } from "./views/volumes.js";
import { spacesView } from "./views/spaces.js";
import { imagesView } from "./views/images.js";
import { guestsView } from "./views/guests.js";
import { portsView } from "./views/ports.js";
import { createView } from "./views/create.js";

const FAST_MS = 2500;
const DEFAULT_MAX_AGE = FAST_MS;
const PROVIDERS_MAX_AGE = 30000;

const VIEWS = {
  overview: overviewView,
  cpu: cpuView,
  instances: instancesView,
  spaces: spacesView,
  images: imagesView,
  guests: guestsView,
  volumes: volumesView,
  ports: portsView,
  create: createView,
};

const LOADERS = {
  health: () => api.get("health", { timeout: 30000 }),
  nodes: () => api.get("nodes", { timeout: 45000 }),
  // The CPU view only needs the rolling series on arrival; afterwards it keeps
  // its own copy and asks for the newest sample alone (a 30 KB payload a second
  // over a tailnet is not free).
  cpu: () => api.get(state.cpuWantHistory ? "cpu" : "cpu?history=0", { timeout: 15000 }),
  gpus: () => api.get("gpus", { timeout: 45000 }),
  guests: () => api.get("guests", { timeout: 45000 }),
  instances: () => api.get("instances", { timeout: 45000 }),
  volumes: () => api.get("volumes", { timeout: 45000 }),
  // `verify` also reads `tailscale serve status`, which is cheap but not free;
  // the view's own maxAge keeps it off the fast tick.
  ports: () => api.get("ports?verify=true", { timeout: 45000 }),
  spaces: () => api.get("spaces", { timeout: 45000 }),
  images: () => api.get("spaces/images", { timeout: 60000 }),
  operations: () => api.get("operations?limit=12", { timeout: 30000 }),
  profiles: () => api.get("profiles", { timeout: 30000 }),
};

let activeName = "overview";
let activeView = null;
let pollTimer = 0;
let inFlight = new Set();
let lastLoaded = Object.create(null);
let providersLoadedAt = 0;
let providersInFlight = false;
let refreshing = false;
let lastErrorToast = 0;
let lastProviderSignature = "";

/* -- data ---------------------------------------------------------------- */
async function loadOne(name) {
  if (inFlight.has(name)) return false;
  const loader = LOADERS[name];
  if (!loader) return false;
  inFlight.add(name);
  // Stamp the request start, not its completion: a slow API response must not
  // push the next poll past its cadence (that would silently halve the rate of
  // the fast endpoints). Failures are stamped too, so a broken slow endpoint is
  // retried on its cadence instead of hammered on every tick.
  lastLoaded[name] = Date.now();
  try {
    state[name] = await loader();
    clearError(name);
    return true;
  } catch (error) {
    markError(name, error.message || String(error));
    return false;
  } finally {
    inFlight.delete(name);
  }
}

function dueNames(specs, force, now) {
  const names = [];
  for (const spec of specs || []) {
    if (!spec || !spec.name || !LOADERS[spec.name]) continue;
    if (inFlight.has(spec.name)) continue;
    const maxAge = spec.maxAgeMs ?? DEFAULT_MAX_AGE;
    const last = lastLoaded[spec.name] || 0;
    if (force || now - last >= maxAge - 200) names.push(spec.name);
  }
  return names;
}

function maybeReportErrors() {
  const names = Object.keys(state.errors);
  if (!names.length) {
    lastErrorToast = 0;
    return;
  }
  const now = Date.now();
  if (now - lastErrorToast < 20000) return;
  lastErrorToast = now;
  const detail = names
    .slice(0, 3)
    .map((name) => `${name}: ${state.errors[name]}`)
    .join(" · ");
  toast("Some data could not be loaded", {
    tone: "error",
    detail,
    timeout: 7000,
  });
}

async function loadProviders({ force = false } = {}) {
  if (providersInFlight) return;
  const now = Date.now();
  if (!force && providersLoadedAt && now - providersLoadedAt < PROVIDERS_MAX_AGE) return;
  providersInFlight = true;
  try {
    const list = await api.loadProviders();
    state.providers = isDemo() ? demoProviders() : list;
    lastProviderSignature = "";
  } catch (_error) {
    // api.loadProviders already degrades to a synthetic local provider.
  } finally {
    providersInFlight = false;
    providersLoadedAt = Date.now();
  }
}

/* -- polling ------------------------------------------------------------- */
function stopPolling() {
  if (pollTimer) {
    window.clearInterval(pollTimer);
    pollTimer = 0;
  }
}

function schedulePoll(immediate) {
  stopPolling();
  const run = () => {
    void runTick(false);
  };
  if (immediate) run();
  // A view may ask for a faster cadence (the CPU view draws at 1 Hz); its own
  // endpoints carry a matching maxAgeMs, so the slow ones keep their budget.
  const view = VIEWS[activeName];
  const interval = (view && view.tickMs) || FAST_MS;
  pollTimer = window.setInterval(run, interval);
}

async function runTick(force = false) {
  if (document.hidden) return;
  if (refreshing && !force) return;
  const view = VIEWS[activeName];
  const specs = (view && view.endpoints) || [];
  const names = dueNames(specs, force, Date.now());

  void loadProviders({ force });

  if (!names.length) {
    updateChrome();
    return;
  }

  const results = await Promise.all(names.map((name) => loadOne(name)));
  if (names.some((name, index) => results[index] && (name === "instances" || name === "health"))) {
    state.lastSync = Date.now();
  }
  maybeReportErrors();
  if (activeView && typeof activeView.update === "function") activeView.update();
  updateChrome();
}

async function refreshAll() {
  if (refreshing) return;
  refreshing = true;
  const button = document.getElementById("refresh-btn");
  if (button) button.classList.add("is-busy");
  try {
    const view = VIEWS[activeName];
    const specs = (view && view.endpoints) || [];
    const names = dueNames(specs, true, Date.now());
    const results = await Promise.all(names.map((name) => loadOne(name)));
    await loadProviders({ force: true });
    if (names.some((name, index) => results[index])) state.lastSync = Date.now();
    maybeReportErrors();
    if (activeView && typeof activeView.update === "function") activeView.update();
    updateChrome();
  } catch (error) {
    toast("Refresh failed", { tone: "error", detail: error.message });
  } finally {
    refreshing = false;
    if (button) button.classList.remove("is-busy");
  }
}

/* -- chrome -------------------------------------------------------------- */
function renderProviders() {
  const root = document.getElementById("providers");
  if (!root) return;
  const list = Array.isArray(state.providers) ? state.providers : [];
  const signature = list
    .map((provider) => `${provider.name}:${provider.kind}:${provider.reachable}`)
    .join("|");
  if (signature === lastProviderSignature) return;
  lastProviderSignature = signature;

  root.replaceChildren(
    ...list.slice(0, 4).map((provider) => {
      const led = el("span", { class: "led" });
      led.dataset.on = provider.reachable ? "true" : "false";
      return el(
        "span",
        {
          class: "pf-label provider-chip",
          dataset: { kind: provider.kind || "local", reachable: String(Boolean(provider.reachable)) },
          title: provider.url ? `${provider.name} · ${provider.url}` : `${provider.name} · ${provider.kind}`,
        },
        [led, el("span", { text: provider.name })],
      );
    }),
  );
}

function updateChrome() {
  const health = state.health;
  const errors = Object.keys(state.errors);
  const status = document.getElementById("link-state");
  if (status) {
    const label = status.querySelector(".link-text");
    let tone = "pending";
    let text = "connecting";
    if (health && health.status === "ok" && !errors.length) {
      tone = "ok";
      text = "online";
    } else if (health && health.status === "degraded") {
      tone = "warn";
      text = "degraded";
    } else if (errors.length && health) {
      tone = "warn";
      text = "partial";
    } else if (errors.length) {
      tone = "down";
      text = "offline";
    }
    if (status.dataset.tone !== tone) status.dataset.tone = tone;
    setText(label, text);
    status.title = health ? `mvm-api ${health.version || ""} · ${health.status || ""}` : "waiting for mvm-api";
  }

  setText(document.querySelector('[data-slot="api-version"]'), (health && health.version) || "—");
  setText(
    document.querySelector('[data-slot="sync"]'),
    state.lastSync ? `synced ${relTime(new Date(state.lastSync))}` : "waiting for first poll",
  );
  renderProviders();
}

/* -- routing ------------------------------------------------------------- */
function routeName() {
  const hash = window.location.hash.replace(/^#\/?/, "").split("?")[0].trim();
  return Object.prototype.hasOwnProperty.call(VIEWS, hash) ? hash : "overview";
}

/** `#/instances?q=agent` -> URLSearchParams("q=agent"); views opt in via applyQuery. */
function routeQuery() {
  const hash = window.location.hash.replace(/^#\/?/, "");
  const index = hash.indexOf("?");
  return new URLSearchParams(index === -1 ? "" : hash.slice(index + 1));
}

function applyRoute(name, { initial = false } = {}) {
  activeName = name;
  activeView = VIEWS[name];

  for (const section of document.querySelectorAll("[data-view]")) {
    section.hidden = section.dataset.view !== name;
  }
  for (const link of document.querySelectorAll(".nav-link")) {
    if (link.dataset.route === name) link.setAttribute("aria-current", "page");
    else link.removeAttribute("aria-current");
  }

  const section = document.getElementById(`view-${name}`);
  if (section && !activeView.mounted) {
    activeView.mount(section);
    activeView.mounted = true;
  }
  if (activeView && typeof activeView.activate === "function") activeView.activate();
  if (activeView && typeof activeView.update === "function") activeView.update();
  // Deep links: the pod yard hands the fleet table `?q=<pod>`.
  if (activeView && typeof activeView.applyQuery === "function") {
    activeView.applyQuery(routeQuery());
  }

  document.title = name === "overview" ? "mvm · mission control" : `mvm · ${name}`;

  if (!initial) window.scrollTo({ top: 0, behavior: "auto" });
  schedulePoll(true);
}

/* -- boot ---------------------------------------------------------------- */
function boot() {
  setRefreshHandler(refreshAll);

  const refreshButton = document.getElementById("refresh-btn");
  if (refreshButton) refreshButton.addEventListener("click", refreshAll);

  window.addEventListener("hashchange", () => applyRoute(routeName()));
  document.addEventListener("visibilitychange", () => {
    if (document.hidden) stopPolling();
    else schedulePoll(true);
  });

  void loadProviders({ force: true }).then(renderProviders);

  applyRoute(routeName(), { initial: true });
  updateChrome();

  window.addEventListener("beforeunload", () => stopPolling());
}

if (document.readyState === "loading") {
  document.addEventListener("DOMContentLoaded", boot, { once: true });
} else {
  boot();
}

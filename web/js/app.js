/*
 * Panel shell: hash router, poll loop, header/footer chrome and the one place
 * where data is fetched and pushed into `store.state`.
 *
 * Polling contract: one interval (~2.5s) for the active view only, with a guard
 * against overlapping ticks and a hard stop while the tab is hidden. Endpoints
 * declare an `every` multiplier so the expensive Proxmox-backed ones are not
 * hit on every single tick.
 */

import * as api from "./api.js";
import { state, setRefreshHandler, markError, clearError } from "./store.js";
import { el, toast } from "./ui.js";
import { relTime, setText } from "./format.js";
import { startBackground } from "./bg.js";
import { overviewView } from "./views/overview.js";
import { instancesView } from "./views/instances.js";
import { volumesView } from "./views/volumes.js";
import { createView } from "./views/create.js";

const POLL_MS = 2500;

const VIEWS = {
  overview: overviewView,
  instances: instancesView,
  volumes: volumesView,
  create: createView,
};

const LOADERS = {
  health: () => api.get("health", { timeout: 30000 }),
  nodes: () => api.get("nodes", { timeout: 45000 }),
  gpus: () => api.get("gpus", { timeout: 45000 }),
  guests: () => api.get("guests", { timeout: 45000 }),
  instances: () => api.get("instances", { timeout: 45000 }),
  volumes: () => api.get("volumes", { timeout: 45000 }),
  operations: () => api.get("operations?limit=12", { timeout: 30000 }),
  profiles: () => api.get("profiles", { timeout: 30000 }),
};

let activeName = "overview";
let activeView = null;
let pollTimer = 0;
let tick = 0;
let inFlight = false;
let refreshing = false;
let lastErrorToast = 0;
let lastProviderSignature = "";
let stopBackground = () => {};

/* -- data ---------------------------------------------------------------- */
async function loadOne(name) {
  const loader = LOADERS[name];
  if (!loader) return;
  try {
    const payload = await loader();
    state[name] = payload;
    clearError(name);
  } catch (error) {
    markError(name, error.message || String(error));
  }
}

async function fetchTick(specs, tickIndex, force = false) {
  const names = [];
  for (const spec of specs || []) {
    if (force || !spec.every || spec.every <= 1 || tickIndex % spec.every === 0) {
      names.push(spec.name);
    }
  }
  if (!names.length) return;
  await Promise.all(names.map((name) => loadOne(name)));
  state.lastSync = Date.now();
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

async function loadProviders() {
  state.providers = await api.loadProviders();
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
  tick = 0;
  const run = () => {
    void runTick();
  };
  if (immediate) run();
  pollTimer = window.setInterval(run, POLL_MS);
}

async function runTick() {
  if (document.hidden || inFlight) return;
  const view = VIEWS[activeName];
  const specs = (view && view.endpoints) || [];
  inFlight = true;
  try {
    await fetchTick(specs, tick);
    tick += 1;
    maybeReportErrors();
    if (activeView && typeof activeView.update === "function") activeView.update();
    updateChrome();
  } catch (error) {
    console.error("poll failed", error);
  } finally {
    inFlight = false;
  }
}

async function refreshAll() {
  if (refreshing) return;
  refreshing = true;
  const button = document.getElementById("refresh-btn");
  if (button) button.classList.add("is-busy");
  try {
    tick = 0;
    const view = VIEWS[activeName];
    await fetchTick((view && view.endpoints) || [], 0, true);
    await loadProviders();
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
    ...list.slice(0, 3).map((provider) => {
      const led = el("span", { class: "led" });
      led.dataset.on = provider.reachable ? "true" : "false";
      const chip = el(
        "span",
        {
          class: "chip provider-chip",
          dataset: { kind: provider.kind || "local", reachable: String(Boolean(provider.reachable)) },
          title: provider.url
            ? `${provider.name} · ${provider.url}`
            : `${provider.name} · ${provider.kind}`,
        },
        [led, el("span", { text: provider.name })],
      );
      return chip;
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
    status.title = health
      ? `mvm-api ${health.version || ""} · ${health.status || ""}`
      : "waiting for mvm-api";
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

  document.title =
    name === "overview" ? "mvm · mission control" : `mvm · ${name}`;

  if (!initial) {
    window.scrollTo({ top: 0, behavior: "auto" });
  }
  schedulePoll(true);
}

/* -- boot ---------------------------------------------------------------- */
function boot() {
  stopBackground = startBackground();
  setRefreshHandler(refreshAll);

  const refreshButton = document.getElementById("refresh-btn");
  if (refreshButton) refreshButton.addEventListener("click", refreshAll);

  window.addEventListener("hashchange", () => applyRoute(routeName()));
  document.addEventListener("visibilitychange", () => {
    if (document.hidden) {
      stopPolling();
    } else {
      schedulePoll(true);
    }
  });

  // Load providers once up front; the header degrades to a local pseudo-entry
  // when the endpoint is not deployed yet, with no error surfaced.
  void loadProviders().then(renderProviders);

  applyRoute(routeName(), { initial: true });
  updateChrome();

  window.addEventListener("beforeunload", () => {
    stopPolling();
    stopBackground();
  });
}

if (document.readyState === "loading") {
  document.addEventListener("DOMContentLoaded", boot, { once: true });
} else {
  boot();
}


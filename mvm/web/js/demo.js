/*
 * DEMO MODE — synthetic instances, for scale testing only.
 *
 * Enable it exclusively through the page URL: `?demo=200` (the query string
 * also works after the hash, e.g. `#/instances?demo=200`). Without that
 * parameter every export here is inert: `demoCount()` returns 0, the demo list
 * is empty, and the panel behaves exactly like production.
 *
 * Guarantees while demo mode is active:
 *   - instance rows are generated locally and deterministically from their
 *     index (demo-001…, stable nodes/providers/profiles/vmids), so sorting,
 *     grouping, selection and the reconcile diff are reproducible;
 *   - no write endpoint is ever called — start/stop/restart/destroy are refused
 *     locally (see views/bulk.js + views/instances.js), only GETs still run;
 *   - the synthetic names are obviously fake and can never collide with a real
 *     mvm guest (which would be dangerous for a destroy).
 *
 * There is no server-side counterpart: a `demo` query parameter is ignored by
 * mvm/panel.py and mvm/api.py.
 */

const MAX_DEMO = 2000;

const DEMO_PROFILES = {
  lightweight: { name: "lightweight", cores: 2, memory_gb: 2, disk_gb: 8 },
  standard: { name: "standard", cores: 4, memory_gb: 8, disk_gb: 20 },
  heavy: { name: "heavy", cores: 8, memory_gb: 24, disk_gb: 40 },
  gpu: { name: "gpu", cores: 8, memory_gb: 24, disk_gb: 40, gpu: true },
};

const PROFILE_CYCLE = ["standard", "lightweight", "heavy", "standard", "gpu", "standard"];
const NODE_CYCLE = ["node-a", "node-b", "node-c"];

const PROVIDERS = [
  { name: "local", kind: "local", reachable: true, version: "9.0", nodes: 3, guests: null, url: null, error: null, synthetic: true },
  { name: "pve-core", kind: "proxmox", reachable: true, version: "8.3", nodes: 2, guests: null, url: "https://pve-core.example:8006", error: null, synthetic: true },
  { name: "pve-edge", kind: "proxmox", reachable: false, version: null, nodes: 1, guests: null, url: "https://pve-edge.example:8006", error: "connection refused", synthetic: true },
];

/* Deterministic 32-bit hash so every synthetic field is reproducible. */
function hash(index, salt) {
  let value = (index + 1) * 2654435761 + salt * 40503;
  value ^= value >>> 13;
  value = Math.imul(value, 1274126177);
  return (value ^ (value >>> 16)) >>> 0;
}

/* Newest synthetic instance was "created" shortly before this fixed epoch, so
 * ages stay plausible across runs instead of drifting with Date.now(). */
const EPOCH = Date.UTC(2026, 10, 1, 6, 0, 0);

let cachedCount = -1;
let cachedInstances = [];
let cachedVolumes = [];

/** Number of synthetic instances requested by the URL, or 0 when not in demo mode. */
export function demoCount() {
  if (typeof window === "undefined" || !window.location) return 0;
  const sources = [window.location.search || ""];
  const hash = window.location.hash || "";
  const queryAt = hash.indexOf("?");
  if (queryAt >= 0) sources.push(hash.slice(queryAt));

  for (const raw of sources) {
    if (!raw) continue;
    let value = null;
    try {
      value = new URLSearchParams(raw).get("demo");
    } catch (_error) {
      value = null;
    }
    if (value === null) continue;
    const count = Number.parseInt(value, 10);
    if (!Number.isFinite(count) || count <= 0) return 0;
    return Math.min(count, MAX_DEMO);
  }
  return 0;
}

export function isDemo() {
  return demoCount() > 0;
}

/** Synthetic providers, used so grouping/problem detection has three distinct sources. */
export function demoProviders() {
  return PROVIDERS.map((provider) => ({ ...provider }));
}

export function demoProfile(name) {
  return Object.prototype.hasOwnProperty.call(DEMO_PROFILES, name) ? DEMO_PROFILES[name] : null;
}

function buildFromCount(count) {
  const instances = [];
  const volumes = [];

  for (let index = 0; index < count; index += 1) {
    const number = index + 1;
    const name = `demo-${String(number).padStart(3, "0")}`;
    const profileName = PROFILE_CYCLE[index % PROFILE_CYCLE.length];
    const node = NODE_CYCLE[index % NODE_CYCLE.length];
    const provider = index % 7 === 5 ? "pve-edge" : index % 3 === 0 ? "pve-core" : "local";
    const slot = hash(index, 1);

    let state = "running";
    if (index % 9 === 4) state = "stopped";
    else if (index % 23 === 7) state = "missing";
    else if (index % 41 === 12) state = "unknown";

    const instance = {
      name,
      vmid: 9100 + number,
      profile: profileName,
      node,
      provider,
      state,
      created_at: new Date(EPOCH - index * 5 * 3600 * 1000 - (slot % 3600) * 1000).toISOString(),
      gpu_id: null,
      gpu_mode: null,
      tags: index % 4 === 0 ? ["demo", "batch"] : ["demo"],
      template: "mvm-trixie",
    };

    if (profileName === "gpu") {
      instance.gpu_id = `GPU-${String(1000 + (hash(index, 2) % 8999))}`;
      instance.gpu_mode = index % 3 === 0 ? "shared" : "exclusive";
    }

    instances.push(instance);

    if (index % 5 === 0 || index % 17 === 3) {
      const volume = {
        name: `demo-data-${String(number).padStart(3, "0")}`,
        path: `/mvm/volumes/demo-data-${String(number).padStart(3, "0")}`,
        node,
        created_at: instance.created_at,
        attachments: [
          { instance: name, mount_path: "/data" },
          ...(index % 17 === 3 ? [{ instance: name, mount_path: "/cache" }] : []),
        ],
        synthetic: true,
      };
      volumes.push(volume);
    }
  }
  return { instances, volumes };
}

/** Deterministic synthetic instance list for the active demo count. */
export function demoInstances() {
  const count = demoCount();
  if (count <= 0) return [];
  if (count !== cachedCount) {
    const built = buildFromCount(count);
    cachedInstances = built.instances;
    cachedVolumes = built.volumes;
    cachedCount = count;
  }
  return cachedInstances;
}

/** Synthetic volume payload matching the shape of `GET /v1/volumes`. */
export function demoVolumes() {
  demoInstances();
  return cachedVolumes;
}

/* -- measurement (demo only) ---------------------------------------------- */
/* A tiny ring buffer plus a debug hook, used by tests/panel_scale_smoke.sh to
 * measure render/update time at 200 rows. Nothing here exists outside demo. */
const samples = [];

export function recordDemoMetrics(sample) {
  if (!isDemo() || !sample) return;
  samples.push(sample);
  while (samples.length > 60) samples.shift();
}

export function demoMetrics() {
  const sorted = samples.map((sample) => sample.updateMs).sort((a, b) => a - b);
  const pick = (fraction) => (sorted.length ? sorted[Math.min(sorted.length - 1, Math.round((sorted.length - 1) * fraction))] : 0);
  return {
    count: demoCount(),
    samples: sorted.length,
    medianMs: pick(0.5),
    p95Ms: pick(0.95),
    maxMs: sorted.length ? sorted[sorted.length - 1] : 0,
    last: samples.length ? samples[samples.length - 1] : null,
  };
}

/**
 * Debug control surface, installed by the instances view only in demo mode.
 * Tests use it to force a full update and read the measured timing.
 */
export function exposeDemoControls(controls) {
  if (!isDemo()) return;
  window.__mvmDemoPanel = {
    ...controls,
    metrics: demoMetrics,
  };
}

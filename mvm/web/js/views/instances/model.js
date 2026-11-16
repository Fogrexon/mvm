/*
 * Instance data model for the scale view: normalise, search, filter, sort and
 * group. Pure (reads the shared store, returns fresh objects), so the view can
 * rebuild it on every poll tick without leaking state.
 */

import { state } from "../../store.js";
import { demoInstances, demoVolumes, demoProfile, isDemo } from "../../demo.js";

export const STATE_FILTERS = ["all", "running", "stopped", "problems"];
export const GROUP_BYS = ["none", "provider", "node", "profile", "state"];
export const SORT_KEYS = [
  "name",
  "state",
  "vmid",
  "profile",
  "node",
  "provider",
  "gpu",
  "cores",
  "memory",
  "disk",
  "mounts",
  "age",
];

const BAD_STATES = new Set(["missing", "error", "failed", "unknown"]);
const STATE_RANK = { running: 0, stopped: 1, missing: 2, unknown: 3, error: 2, failed: 2 };
const COLLATOR = new Intl.Collator(undefined, { numeric: true, sensitivity: "base" });

/** Real instance rows, or the deterministic synthetic set in demo mode. */
export function instanceList() {
  const payload = state.instances;
  const real = payload && Array.isArray(payload.instances) ? payload.instances : [];
  if (isDemo()) return demoInstances();
  return real;
}

function volumeList() {
  const payload = state.volumes;
  const real = payload && Array.isArray(payload.volumes) ? payload.volumes : [];
  if (!isDemo()) return real;
  return [...demoVolumes(), ...real];
}

export function profileFor(name) {
  const payload = state.profiles;
  const profiles = payload && Array.isArray(payload.profiles) ? payload.profiles : [];
  const match = profiles.find((profile) => profile.name === name);
  if (match) return match;
  return isDemo() ? demoProfile(name) : null;
}

function providerFor(name) {
  if (!name) return null;
  const providers = Array.isArray(state.providers) ? state.providers : [];
  return providers.find((provider) => provider.name === name) || null;
}

function portList() {
  const payload = state.ports;
  const rows = payload && Array.isArray(payload.ports) ? payload.ports : [];
  if (!isDemo()) return rows;
  // Demo mode has no published ports of its own; the real ones still apply.
  return rows;
}

/** Published ports that belong to one instance, sorted by guest port. */
function portsFor(instanceName) {
  return portList()
    .filter((row) => row.instance === instanceName)
    .slice()
    .sort((a, b) => Number(a.guest_port) - Number(b.guest_port));
}

function mountsFor(instanceName, volumes) {
  const mounts = [];
  for (const volume of volumes) {
    const attachments = Array.isArray(volume.attachments) ? volume.attachments : [];
    for (const attachment of attachments) {
      if (attachment.instance === instanceName) {
        mounts.push({
          volumeName: volume.name,
          path: volume.path,
          mountPath: attachment.mount_path,
        });
      }
    }
  }
  return mounts;
}

/**
 * Why this instance counts as a "problem", using only data the panel actually
 * has: a broken state reported by the provisioner, or a provider that the
 * providers endpoint marks unreachable (its rows are probably stale).
 */
export function problemFor(instance) {
  const instanceState = String(instance.state || "").toLowerCase();
  if (BAD_STATES.has(instanceState)) return `state ${instanceState}`;
  if (!instanceState) return "state unknown";
  const provider = providerFor(instance.provider);
  if (provider && provider.reachable === false) return `provider ${provider.name} unreachable`;
  return null;
}

function specsFor(instance, profile) {
  const cores = Number(instance.cores ?? profile?.cores);
  const memoryGb = Number(instance.memory_gb ?? (profile ? profile.memory_gb ?? Number(profile.memory_mb) / 1024 : NaN));
  const diskGb = Number(instance.disk_gb ?? profile?.disk_gb);
  return {
    cores: Number.isFinite(cores) ? cores : null,
    memoryGb: Number.isFinite(memoryGb) ? memoryGb : null,
    diskGb: Number.isFinite(diskGb) ? diskGb : null,
  };
}

function searchHaystack(instance) {
  return [
    instance.name,
    instance.vmid,
    instance.profile,
    instance.node,
    instance.provider,
    instance.gpu_id,
    instance.state,
    Array.isArray(instance.tags) ? instance.tags.join(" ") : "",
  ]
    .filter((part) => part !== null && part !== undefined && part !== "")
    .join(" ")
    .toLowerCase();
}

/** Every token must match, so "node-a running" narrows instead of widening. */
function matchesQuery(haystack, tokens) {
  for (const token of tokens) {
    if (!haystack.includes(token)) return false;
  }
  return true;
}

function matchesStateFilter(entry, stateFilter) {
  switch (stateFilter) {
    case "running":
      return entry.instance.state === "running";
    case "stopped":
      return entry.instance.state === "stopped";
    case "problems":
      return Boolean(entry.problem);
    case "all":
    default:
      return true;
  }
}

export function sortValue(entry, key) {
  const instance = entry.instance;
  switch (key) {
    case "name":
      return instance.name;
    case "state":
      return STATE_RANK[String(instance.state || "").toLowerCase()] ?? 9;
    case "vmid":
      return Number(instance.vmid) || 0;
    case "profile":
      return instance.profile || "";
    case "node":
      return instance.node || "";
    case "provider":
      return instance.provider || "";
    case "gpu":
      return instance.gpu_id || "\uffff";
    case "cores":
      return entry.specs.cores ?? -1;
    case "memory":
      return entry.specs.memoryGb ?? -1;
    case "disk":
      return entry.specs.diskGb ?? -1;
    case "mounts":
      return entry.mounts.length;
    case "age":
      return Date.parse(instance.created_at || "") || 0;
    default:
      return instance.name;
  }
}

function compareEntries(a, b, key) {
  const left = sortValue(a, key);
  const right = sortValue(b, key);
  let result = 0;
  if (typeof left === "number" && typeof right === "number") result = left - right;
  else result = COLLATOR.compare(String(left), String(right));
  if (result !== 0) return result;
  // Stable, predictable tie-break: name, then vmid.
  const byName = COLLATOR.compare(String(a.instance.name), String(b.instance.name));
  if (byName !== 0) return byName;
  return (Number(a.instance.vmid) || 0) - (Number(b.instance.vmid) || 0);
}

export function groupKeyFor(instance, groupBy) {
  switch (groupBy) {
    case "provider":
      return instance.provider || "local";
    case "node":
      return instance.node || "unknown node";
    case "profile":
      return instance.profile || "unknown profile";
    case "state":
      return String(instance.state || "unknown");
    case "none":
    default:
      return "";
  }
}

function countsFor(entries) {
  const counts = { total: entries.length, running: 0, stopped: 0, problems: 0 };
  for (const entry of entries) {
    if (entry.instance.state === "running") counts.running += 1;
    else if (entry.instance.state === "stopped") counts.stopped += 1;
    if (entry.problem) counts.problems += 1;
  }
  return counts;
}

/**
 * Build the whole view model for one render:
 *   entries   — every instance, annotated (profile specs, mounts, problem)
 *   filtered  — entries matching search + state filter, sorted
 *   groups    — filtered entries bucketed by the active group-by
 *   counts    — visible/total/running/problems for the header
 */
export function buildModel({ query = "", stateFilter = "all", sortKey = "name", sortDir = 1, groupBy = "none" } = {}) {
  const volumes = volumeList();
  const tokens = String(query).trim().toLowerCase().split(/\s+/).filter(Boolean);
  const payloadErrors = state.instances && Array.isArray(state.instances.errors) ? state.instances.errors : [];

  const entries = instanceList().map((instance) => {
    const profile = profileFor(instance.profile);
    return {
      instance,
      profile,
      specs: specsFor(instance, profile),
      mounts: mountsFor(instance.name, volumes),
      ports: portsFor(instance.name),
      problem: problemFor(instance),
      haystack: searchHaystack(instance),
    };
  });

  const filtered = entries
    .filter((entry) => matchesStateFilter(entry, stateFilter))
    .filter((entry) => (tokens.length ? matchesQuery(entry.haystack, tokens) : true))
    .sort((a, b) => compareEntries(a, b, sortKey) * (sortDir < 0 ? -1 : 1));

  const groups = [];
  if (groupBy !== "none") {
    const buckets = new Map();
    for (const entry of filtered) {
      const key = groupKeyFor(entry.instance, groupBy);
      let bucket = buckets.get(key);
      if (!bucket) {
        bucket = { key, label: key, entries: [] };
        buckets.set(key, bucket);
      }
      bucket.entries.push(entry);
    }
    for (const bucket of buckets.values()) {
      groups.push({ key: bucket.key, label: bucket.label, entries: bucket.entries, counts: countsFor(bucket.entries) });
    }
    if (groupBy === "state") {
      groups.sort((a, b) => {
        const rankA = STATE_RANK[String(a.key).toLowerCase()] ?? 9;
        const rankB = STATE_RANK[String(b.key).toLowerCase()] ?? 9;
        if (rankA !== rankB) return rankA - rankB;
        return COLLATOR.compare(a.key, b.key);
      });
    } else {
      groups.sort((a, b) => b.entries.length - a.entries.length || COLLATOR.compare(a.key, b.key));
    }
  }

  const byName = new Map();
  for (const entry of entries) byName.set(entry.instance.name, entry);

  return {
    entries,
    filtered,
    groups,
    byName,
    counts: {
      ...countsFor(entries),
      visible: filtered.length,
      error: payloadErrors,
    },
    demo: isDemo(),
    tokens,
  };
}

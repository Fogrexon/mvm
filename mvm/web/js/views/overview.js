/*
 * Overview: fleet metrics, per-node capacity rings, the GPU fabric and a
 * compact operations feed.
 */

import * as api from "../api.js";
import { state } from "../store.js";
import { el, icon, reconcile, svgEl } from "../ui.js";
import {
  animateNumber,
  bytes,
  clamp,
  duration,
  heatColor,
  num,
  pct,
  ratio,
  relTime,
  setMeter,
  setRing,
  setText,
  toneFor,
} from "../format.js";

const RING_RADIUS = 46;
const VOLUME_USAGE_MAX_AGE = 60000;

/* The list endpoint carries attachments but not measured usage; the detail
 * endpoint does. Keep a short-lived local cache so the poll loop stays cheap. */
let volumeUsage = Object.create(null);
let volumeUsageAt = 0;
let volumeUsagePending = false;

function ensureVolumeUsage() {
  const names = volumeRows()
    .map((volume) => volume && volume.name)
    .filter((name) => typeof name === "string" && name);
  if (!names.length) return;
  const fresh = Date.now() - volumeUsageAt < VOLUME_USAGE_MAX_AGE;
  if (fresh && names.every((name) => Object.prototype.hasOwnProperty.call(volumeUsage, name))) return;
  if (volumeUsagePending) return;
  volumeUsagePending = true;
  void Promise.all(
    names.map(async (name) => {
      try {
        const payload = await api.get(`volumes/${encodeURIComponent(name)}`, { timeout: 30000 });
        return [name, Number(payload && payload.disk_usage_bytes)];
      } catch (_error) {
        return [name, null];
      }
    }),
  )
    .then((entries) => {
      const next = Object.create(null);
      for (const [name, usage] of entries) {
        // Cache failures as well, so a broken detail endpoint is retried on the
        // cache cadence instead of on every poll tick.
        next[name] = Number.isFinite(usage) ? usage : null;
      }
      volumeUsage = next;
      volumeUsageAt = Date.now();
    })
    .catch(() => {
      volumeUsage = Object.create(null);
      volumeUsageAt = 0;
    })
    .finally(() => {
      volumeUsagePending = false;
      if (overviewView.root) overviewView.renderFleet();
    });
}

/** Mounts are derived from API data only: instance name + attachment records. */
function mountsFor(instanceName) {
  if (!instanceName) return [];
  const mounts = [];
  for (const volume of volumeRows()) {
    if (!volume) continue;
    const attachments = Array.isArray(volume.attachments) ? volume.attachments : [];
    for (const attachment of attachments) {
      if (!attachment || attachment.instance !== instanceName) continue;
      mounts.push({
        name: volume.name,
        path: attachment.mount_path || "",
        usage: volumeUsage[volume.name],
      });
    }
  }
  return mounts;
}

/* -- small builders ------------------------------------------------------- */
function buildRing(tone, label) {
  const circle = svgEl("circle", { class: "ring-value", cx: 60, cy: 60, r: RING_RADIUS });
  const svg = svgEl("svg", { class: "ring-svg", viewBox: "0 0 120 120", "aria-hidden": "true" }, [
    svgEl("circle", { class: "ring-track", cx: 60, cy: 60, r: RING_RADIUS }),
    circle,
  ]);
  const number = el("span", { class: "ring-num" });
  const node = el("div", { class: "ring", dataset: { tone } }, [
    el("div", { class: "ring-figure" }, [svg, number]),
    el("span", { class: "ring-cap", text: label }),
    el("span", { class: "ring-sub" }),
  ]);
  node.__circle = circle;
  node.__number = number;
  node.__sub = node.querySelector(".ring-sub");
  node.__baseTone = tone;
  return node;
}

function buildMetric({ tone, label, sub }) {
  const value = el("span", { class: "stat-value" });
  const total = el("small");
  const fill = el("div", { class: "meter-fill" });
  const node = el("div", { class: "metric", dataset: tone ? { tone } : {} }, [
    el("p", { class: "metric-label", text: label }),
    el("p", { class: "metric-value" }, [value, total]),
    el("p", { class: "metric-sub", text: sub }),
    el("div", { class: "metric-meter" }, [el("div", { class: "meter" }, [fill])]),
  ]);
  node.__value = value;
  node.__total = total;
  node.__fill = fill;
  return node;
}

function buildNodeCard() {
  const card = el("article", { class: "node-card glass" });
  const name = el("span");
  const statusPill = el("span", { class: "state-pill" });
  const sub = el("div", { class: "node-sub" });
  const rings = el("div", { class: "rings node-rings" }, [
    buildRing("cpu", "CPU"),
    buildRing("mem", "RAM"),
    buildRing("disk", "Disk"),
  ]);
  const summary = el("div", { class: "node-summary" });
  const storages = el("div", { class: "storage-list" });
  const gpuChips = el("div", { class: "gpu-chips" });

  card.append(
    el("header", { class: "node-head" }, [
      el("div", {}, [
        el("h2", { class: "node-title" }, [icon("node"), name]),
        sub,
      ]),
      statusPill,
    ]),
    rings,
    summary,
    storages,
    gpuChips,
  );

  card.__refs = {
    name,
    statusPill,
    sub,
    rings,
    summary,
    storages,
    gpuChips,
    cpu: rings.children[0],
    mem: rings.children[1],
    disk: rings.children[2],
  };
  return card;
}

function buildGpuCard() {
  const card = el("div", { class: "gpu-card" });
  const model = el("div", { class: "gpu-model" });
  const sub = el("div", { class: "gpu-sub" });
  const pill = el("span", { class: "state-pill" });
  const meta = el("div", { class: "gpu-meta" });
  // VRAM: the thick bar is measured use, the hairline under it is what the
  // shared holders reserved. Both share the GPU's capacity as their scale.
  const vramLabel = el("div", { class: "gpu-vram-label" });
  const used = buildPodBar("mem");
  const reserved = buildPodBar("disk");
  const vram = el("div", { class: "gpu-vram" }, [vramLabel, used.bar, reserved.bar]);
  card.append(
    el("div", { class: "gpu-head" }, [el("div", {}, [model, sub]), pill]),
    vram,
    meta,
  );
  card.__refs = { model, sub, pill, meta, vram, vramLabel, used, reserved };
  return card;
}

function buildActivityItem() {
  const dot = el("span", { class: "activity-dot" });
  const action = el("div", { class: "activity-action" });
  const detail = el("div", { class: "activity-detail" });
  const time = el("span", { class: "activity-time" });
  const item = el("li", { class: "activity-item" }, [
    dot,
    el("div", { class: "activity-main" }, [action, detail]),
    time,
  ]);
  item.__refs = { dot, action, detail, time };
  return item;
}

/* -- data helpers --------------------------------------------------------- */
function instanceRows() {
  const payload = state.instances;
  return payload && Array.isArray(payload.instances) ? payload.instances : [];
}

function volumeRows() {
  const payload = state.volumes;
  return payload && Array.isArray(payload.volumes) ? payload.volumes : [];
}

function gpuRows() {
  const payload = state.gpus;
  return payload && Array.isArray(payload.gpus) ? payload.gpus : [];
}

function mib(value) {
  return value === null || value === undefined ? "?" : bytes(Number(value) * 1048576);
}

function renderVram(refs, gpu) {
  const usage = gpu.usage || null;
  const capacity = Number(gpu.capacity_mb) || Number(usage && usage.total_mb) || 0;
  const reserved = Number(gpu.reserved_mb) || 0;
  if (!usage && !capacity) {
    refs.vram.hidden = true;
    return;
  }
  refs.vram.hidden = false;
  const parts = [];
  if (usage && usage.error) parts.push("VRAM usage unavailable");
  else if (usage) parts.push(`VRAM ${mib(usage.used_mb)} / ${capacity ? mib(capacity) : "?"}`);
  if (reserved) parts.push(`reserved ${mib(reserved)}`);
  setText(refs.vramLabel, parts.join(" · "));
  refs.vramLabel.title = usage && usage.error ? String(usage.error) : String(usage && usage.source || "");
  const usedFraction = capacity && usage && !usage.error ? ratio(usage.used_mb, capacity) : 0;
  refs.used.fill.style.width = `${(clamp(usedFraction) * 100).toFixed(2)}%`;
  refs.reserved.fill.style.width = `${(clamp(capacity ? reserved / capacity : 0) * 100).toFixed(2)}%`;
}

function holderChip(row) {
  const used = row.used_mb;
  const reservedText = Number(row.mem_mb) ? mib(row.mem_mb) : null;
  let text = `→ ${row.instance}`;
  if (used !== null && used !== undefined) {
    text += ` ${mib(used)}${reservedText ? ` / ${reservedText}` : ""}`;
  } else if (reservedText) {
    text += ` (${reservedText})`;
  }
  const kind = row.status === "over" ? "chip-danger" : "chip-warn";
  const chip = el("span", { class: `chip ${kind}`, text });
  if (row.status === "over") chip.title = "using more VRAM than reserved";
  else if (row.status === "unreserved") chip.title = "shared without a VRAM reservation";
  return chip;
}

function leaseForGpu(gpu) {
  if (gpu && gpu.lease) return gpu.lease;
  const match = gpuRows().find((row) => row.lease_id === (gpu && gpu.lease_id));
  return match && match.lease ? match.lease : null;
}

/* -- storage ---------------------------------------------------------------
 * Render the API's storage rows as they are: no grouping by capacity, no
 * summing, no reordering. Disabled or zero-capacity rows stay visible and are
 * labelled instead of being silently dropped.
 */
function storageRows(node) {
  return (node && Array.isArray(node.storages) ? node.storages : [])
    .filter(Boolean)
    .map((storage) => ({
      storage: String(storage.storage ?? ""),
      active: storage.active !== false,
      total: Number(storage.total) || 0,
      used: Number(storage.used) || 0,
      used_fraction: Number(storage.used_fraction) || 0,
    }));
}

/* -- pod yard -------------------------------------------------------------
 * One dock per node, one tile per pod. The tile encodes instead of explaining:
 * the tile's colour and its top bar are CPU load on the shared heat ramp, the
 * violet bar is memory held and the amber hairline is disk held. Numbers,
 * uptime and traffic stay in the tooltip, so the yard reads at a glance.
 */

function liveOf(row) {
  return row && row.live && typeof row.live === "object" ? row.live : {};
}

function hasGpu(row) {
  if (!row) return false;
  if (row.gpu_id || row.gpu_lease) return true;
  return Boolean(row.gpu && row.gpu !== "-");
}

function buildPodBar(kind) {
  const fill = el("span", { class: "pod-fill" });
  const bar = el("div", { class: `pod-bar pod-bar-${kind}` }, [fill]);
  return { bar, fill };
}

function buildPod() {
  const name = el("span", { class: "pod-name" });
  const flag = el("span", { class: "pod-flag" });
  const meta = el("p", { class: "pod-meta" });
  const disk = el("div", { class: "pod-disk" });
  const bars = {
    cpu: buildPodBar("cpu"),
    mem: buildPodBar("mem"),
    disk: buildPodBar("disk"),
  };
  bars.disk.bar.title = "rootfs disk usage";
  const pod = el("a", { class: "pod pod-enter", href: "#/instances", dataset: { state: "unknown" } }, [
    el("header", { class: "pod-head" }, [el("span", { class: "pod-light" }), name, flag]),
    el("div", { class: "pod-bars" }, [bars.cpu.bar, bars.mem.bar, bars.disk.bar]),
    meta,
    disk,
  ]);
  pod.__refs = { name, flag, meta, disk, bars };
  pod.addEventListener("animationend", (event) => {
    if (event.target === pod) pod.classList.remove("pod-enter");
  });
  return pod;
}

function paintPod(pod, row) {
  const refs = pod.__refs;
  const live = liveOf(row);
  const stateName = String(row.state || live.status || "unknown").toLowerCase();
  const name = row.name || live.name || `#${row.vmid ?? "?"}`;
  pod.dataset.state = stateName;
  setText(refs.name, name);
  pod.href = `#/instances?q=${encodeURIComponent(name)}`;

  // Proxmox reports a fraction of one core, so 100 % == one core pinned and a
  // four-core container can legitimately read past 100 %.
  const cpu = Math.max(0, Number(live.cpu) || 0);
  const cpuPercent = cpu * 100;
  const cpuFill = cpu > 0 ? Math.max(1.5, clamp(cpu) * 100) : 0;
  const heat = heatColor(cpu, { alpha: 1, floor: 0.04 });
  // Tint = CPU load. The sqrt keeps a 2 % pod visibly cooler than a 60 % one
  // instead of letting both disappear into the surface.
  pod.style.setProperty(
    "--pod-heat",
    heatColor(cpu, { alpha: 0.1 + 0.45 * Math.sqrt(clamp(cpu)) }),
  );
  pod.style.setProperty("--pod-cpu", heat);
  refs.bars.cpu.fill.style.width = `${cpuFill.toFixed(2)}%`;

  const memFraction = ratio(live.mem, live.maxmem);
  refs.bars.mem.fill.style.width = `${(memFraction * 100).toFixed(2)}%`;
  const diskFraction = ratio(live.disk, live.maxdisk);
  refs.bars.disk.fill.style.width = `${(diskFraction * 100).toFixed(2)}%`;

  const cores = Number(live.maxcpu) || null;
  const memTotal = Number(live.maxmem) || null;
  setText(
    refs.meta,
    [cores ? `${cores}c` : null, memTotal ? bytes(memTotal) : null, row.vmid ? `#${row.vmid}` : null]
      .filter(Boolean)
      .join(" · "),
  );

  // The live record's disk figures are rootfs only. Volume usage is a separate
  // API fact: each mount gets its own entry; nothing is added together.
  const diskUsed = Number(live.disk) || 0;
  const diskTotal = Number(live.maxdisk) || 0;
  const rootfsText = diskTotal > 0
    ? `disk ${bytes(diskUsed)}/${bytes(diskTotal)} (rootfs)`
    : (diskUsed > 0 ? `disk ${bytes(diskUsed)} (rootfs)` : null);
  const mounts = mountsFor(row.name);
  const measured = mounts.filter((mount) => Number.isFinite(mount.usage));
  const volumeTexts = measured.map((mount) => `vol ${mount.name} ${bytes(mount.usage)}`);
  // Never print a partial volume name or "n/a" per mount: one compact marker
  // says the usage could not be read, and the whole line stays short.
  if (mounts.length && measured.length < mounts.length) volumeTexts.push("vol —");
  // Each disk fact is its own element, so one long label cannot push the
  // others out of the tile or truncate them into unreadable fragments.
  refs.disk.replaceChildren(
    ...[rootfsText, ...volumeTexts]
      .filter(Boolean)
      .map((text) => el("span", { class: "pod-disk-item", text })),
  );
  refs.disk.hidden = !rootfsText && !volumeTexts.length;

  const gpu = hasGpu(row);
  pod.classList.toggle("has-gpu", gpu);
  refs.flag.replaceChildren();
  if (gpu) {
    const lease = row.gpu_lease || {};
    refs.flag.title = lease.instance
      ? `GPU lease: ${lease.gpu_id || row.gpu_id || "gpu"} → ${lease.instance}`
      : `GPU attached: ${row.gpu_id || "gpu"}`;
    refs.flag.append(icon("bolt"));
  } else {
    refs.flag.removeAttribute("title");
  }

  const detail = [
    `${name} · ${row.profile || "custom"} · ${stateName}`,
    row.vmid ? `vmid ${row.vmid}` : null,
    cores ? `${cores} cores` : null,
    `cpu ${cpuPercent.toFixed(1)}% of one core`,
    memTotal ? `mem ${bytes(live.mem)} / ${bytes(memTotal)}` : null,
    rootfsText,
    ...mounts.map((mount) =>
      `volume ${mount.name} → ${mount.path || "/"}: ${
        Number.isFinite(mount.usage) ? bytes(mount.usage) : "usage unavailable"
      }`,
    ),
    stateName === "running" && Number(live.uptime) ? `up ${duration(live.uptime)}` : null,
    Number(live.netin) || Number(live.netout)
      ? `net ${bytes(live.netin)} in / ${bytes(live.netout)} out`
      : null,
    row.ip || null,
    gpu ? "GPU attached" : null,
  ].filter(Boolean);
  pod.title = detail.join("\n");
  pod.setAttribute("aria-label", `${detail[0]} — open in instances`);
}

function buildDock() {
  const pods = el("div", { class: "dock-pods" });
  const name = el("span", { class: "dock-name" });
  const count = el("span", { class: "dock-count" });
  const head = el("header", { class: "dock-head" }, [icon("node", "dock-icon"), name, count]);
  const dock = el("section", { class: "dock" }, [head, pods]);
  dock.__refs = { pods, name, count, head };
  return dock;
}

function paintDock(dock, group) {
  const refs = dock.__refs;
  setText(refs.name, group.node);
  const running = group.pods.filter((row) => String(row.state).toLowerCase() === "running").length;
  setText(refs.count, `${running}/${group.pods.length}`);

  // Node totals live in the dock's tooltip; the tiles below already show the
  // per-pod truth, so the header stays quiet.
  let cpu = 0;
  let mem = 0;
  let maxmem = 0;
  for (const row of group.pods) {
    const live = liveOf(row);
    cpu += Math.max(0, Number(live.cpu) || 0);
    mem += Number(live.mem) || 0;
    maxmem += Number(live.maxmem) || 0;
  }
  refs.head.title = `${cpu.toFixed(2)} cores busy · ${bytes(mem)}`
    + (maxmem ? ` / ${bytes(maxmem)}` : "")
    + ` across ${group.pods.length} pods`;

  reconcile(refs.pods, group.pods, {
    key: (row) => row.name,
    create: () => buildPod(),
    update: (node, row) => paintPod(node, row),
  });
}

/* -- view ----------------------------------------------------------------- */
export const overviewView = {
  mounted: false,
  endpoints: [
    { name: "health", maxAgeMs: 5000 },
    { name: "instances", maxAgeMs: 5000 },
    { name: "nodes", maxAgeMs: 15000 },
    { name: "gpus", maxAgeMs: 20000 },
    { name: "volumes", maxAgeMs: 20000 },
    { name: "operations", maxAgeMs: 10000 },
  ],

  mount(root) {
    this.root = root;
    this.metricEls = {
      instances: buildMetric({ tone: "guest", label: "Instances", sub: "running / total" }),
      gpus: buildMetric({ tone: "gpu", label: "GPU leases", sub: "leased / available" }),
      volumes: buildMetric({ tone: "vol", label: "Volumes", sub: "attached / known" }),
    };
    const metrics = root.querySelector('[data-slot="metrics"]');
    metrics.append(this.metricEls.instances, this.metricEls.gpus, this.metricEls.volumes);

    this.nodeContainer = root.querySelector('[data-slot="nodes"]');
    this.gpuContainer = root.querySelector('[data-slot="gpus"]');
    this.activityContainer = root.querySelector('[data-slot="activity"]');
    this.gpuMode = root.querySelector('[data-slot="gpu-mode"]');
    this.fleetContainer = root.querySelector('[data-slot="fleet"]');
    this.fleetHint = root.querySelector('[data-slot="fleet-hint"]');
    this.actions = root.querySelector('[data-slot="overview-actions"]');
    this.update();
  },

  update() {
    if (!this.root) return;
    ensureVolumeUsage();
    this.renderChrome();
    this.renderMetrics();
    this.renderFleet();
    this.renderNodes();
    this.renderGpus();
    this.renderActivity();
  },

  renderChrome() {
    const health = state.health;
    if (!this.actions) return;
    const chips = [];
    if (health && health.local_node) {
      chips.push(el("span", { class: "chip" }, [icon("node"), el("span", { text: health.local_node })]));
    }
    if (health && health.pve && health.pve.version) {
      chips.push(el("span", { class: "chip chip-muted", text: `PVE ${health.pve.version.split("/")[0]}` }));
    }
    if (health && health.mode) {
      chips.push(el("span", { class: "chip chip-muted", text: `mode: ${health.mode}` }));
    }
    if (health && health.pve && health.pve.ok === false) {
      chips.push(el("span", { class: "chip chip-danger" }, [icon("alert"), el("span", { text: "PVE unreachable" })]));
    }
    this.actions.replaceChildren(...chips);
  },

  renderMetrics() {
    const instances = instanceRows();
    const running = instances.filter((row) => row.state === "running").length;
    const volumes = volumeRows();
    const attached = volumes.reduce(
      (total, row) => total + (Array.isArray(row.attachments) ? row.attachments.length : 0),
      0,
    );
    const gpus = gpuRows();
    const leased = gpus.filter((gpu) => Boolean(leaseForGpu(gpu))).length;

    // A failed or unfinished request is not an empty result. Show "—" so an
    // error can never be mistaken for a healthy zero.
    const unknown = (name) => state[name] === null || Boolean(state.errors && state.errors[name]);
    this.fillMetric(
      this.metricEls.instances,
      running,
      `/ ${num(instances.length)}`,
      ratio(running, instances.length || 1),
      unknown("instances"),
    );
    this.fillMetric(
      this.metricEls.gpus,
      leased,
      `/ ${num(gpus.length)}`,
      ratio(leased, gpus.length || 1),
      unknown("gpus"),
    );
    this.fillMetric(
      this.metricEls.volumes,
      attached,
      `/ ${num(volumes.length)}`,
      ratio(attached, volumes.length || 1),
      unknown("volumes"),
    );
  },

  fillMetric(metric, value, totalText, fraction, unknown = false) {
    if (!metric) return;
    metric.dataset.state = unknown ? "unknown" : "known";
    const meter = metric.querySelector(".metric-meter");
    if (unknown) {
      setText(metric.__value, "—");
      setText(metric.__total, "");
      meter.hidden = true;
      return;
    }
    meter.hidden = false;
    animateNumber(metric.__value, value, (v) => num(v));
    setText(metric.__total, totalText);
    if (fraction === null || fraction === undefined) {
      meter.hidden = true;
    } else {
      setMeter(metric.__fill, fraction);
    }
  },

  renderFleet() {
    const rows = instanceRows();
    const groups = new Map();
    for (const row of rows) {
      const node = row.node || "unassigned";
      if (!groups.has(node)) groups.set(node, []);
      groups.get(node).push(row);
    }
    const docks = [...groups.entries()]
      .map(([node, pods]) => ({
        node,
        pods: pods.slice().sort((a, b) => String(a.name).localeCompare(String(b.name))),
      }))
      .sort((a, b) => String(a.node).localeCompare(String(b.node)));
    const running = rows.filter((row) => String(row.state).toLowerCase() === "running").length;
    setText(
      this.fleetHint,
      docks.length ? `${num(rows.length)} pods · ${running} running · ${docks.length} node${docks.length === 1 ? "" : "s"}` : "",
    );
    if (!this.fleetContainer) return;
    if (!docks.length) {
      this.fleetContainer.replaceChildren(
        el("p", { class: "preview-empty", text: "No pods yet — create one and watch it land here." }),
      );
      return;
    }
    if (this.fleetContainer.querySelector(".preview-empty")) {
      this.fleetContainer.replaceChildren();
    }
    reconcile(this.fleetContainer, docks, {
      key: (dock) => dock.node,
      create: () => buildDock(),
      update: (node, dock) => paintDock(node, dock),
    });
  },

  renderNodes() {
    const payload = state.nodes;
    const nodes = payload && Array.isArray(payload.nodes) ? payload.nodes : [];
    if (!nodes.length) {
      if (!this.nodeContainer.firstElementChild) {
        this.nodeContainer.append(
          el("article", { class: "node-card glass" }, [
            el("div", { class: "panel-head" }, [
              el("h2", { class: "panel-title", text: "Nodes" }),
              el("span", { class: "panel-hint", text: state.errors.nodes ? "unavailable" : "waiting" }),
            ]),
            el("p", { class: "preview-empty", text: state.errors.nodes || "No nodes reported yet." }),
          ]),
        );
      }
      return;
    }
    if (this.nodeContainer.querySelector(".preview-empty")) {
      this.nodeContainer.replaceChildren();
    }
    reconcile(this.nodeContainer, nodes, {
      key: (node) => node.node,
      create: () => buildNodeCard(),
      update: (card, node) => this.paintNode(card, node),
    });
  },

  paintNode(card, node) {
    const refs = card.__refs;
    setText(refs.name, node.node || "node");

    const status = String(node.status || "unknown");
    refs.statusPill.dataset.state = status === "online" ? "running" : "missing";
    setText(refs.statusPill, status);

    const subChips = [];
    if (node.placement) subChips.push(el("span", { class: "chip chip-ok", text: "placement" }));
    else subChips.push(el("span", { class: "chip chip-muted", text: "no placement" }));
    if (node.configured === false) {
      subChips.push(el("span", { class: "chip chip-muted", text: "not in nodes: list" }));
    }
    const rootfs = node.rootfs_storage || {};
    if (rootfs.storage) subChips.push(el("span", { class: "chip chip-muted", text: rootfs.storage }));
    refs.sub.replaceChildren(...subChips);

    // CPU / RAM / rootfs rings.
    const cpuFraction = clamp(node.cpu);
    setRing(refs.cpu.__circle, cpuFraction);
    // The CPU ring wears the heat ramp, so "how red" reads as "how loaded".
    refs.cpu.__circle.style.stroke = heatColor(cpuFraction, { alpha: 1, floor: 0.06 });
    animateNumber(refs.cpu.__number, cpuFraction * 100, (v) => `${v.toFixed(v < 10 ? 1 : 0)}%`);
    setText(refs.cpu.__sub, `${num(node.maxcpu || 0)} cores`);
    refs.cpu.dataset.tone = "cpu";

    const memFraction = ratio(node.mem, node.maxmem);
    setRing(refs.mem.__circle, memFraction);
    animateNumber(refs.mem.__number, memFraction * 100, (v) => `${v.toFixed(v < 10 ? 1 : 0)}%`);
    setText(refs.mem.__sub, `${bytes(node.mem)} / ${bytes(node.maxmem)}`);
    refs.mem.dataset.tone = toneFor(memFraction) || "mem";

    const diskTotal = Number(rootfs.total) || 0;
    const diskFree = Number(rootfs.avail) || 0;
    const diskFraction = diskTotal > 0 ? ratio(diskTotal - diskFree, diskTotal) : 0;
    setRing(refs.disk.__circle, diskFraction);
    animateNumber(refs.disk.__number, diskFraction * 100, (v) => `${v.toFixed(v < 10 ? 1 : 0)}%`);
    setText(refs.disk.__sub, diskTotal > 0 ? `${bytes(diskFree)} free` : "no rootfs");
    refs.disk.dataset.tone = toneFor(diskFraction) || "disk";

    refs.summary.replaceChildren(
      el("span", {}, ["up ", el("b", { text: duration(node.uptime) })]),
      el("span", {}, [el("b", { text: num((node.storages || []).length) }), " storages"]),
    );

    reconcile(refs.storages, storageRows(node), {
      key: (storage) => storage.storage,
      create: () => {
        const fill = el("div", { class: "meter-fill" });
        const title = el("span", { class: "storage-name-main" });
        const status = el("span", { class: "storage-status" });
        const row = el("div", { class: "storage-row" }, [
          el("span", { class: "storage-name" }, [title, status]),
          el("div", { class: "meter" }, [fill]),
          el("span", { class: "storage-nums" }),
        ]);
        row.__title = title;
        row.__status = status;
        row.__fill = fill;
        row.__meter = row.children[1];
        return row;
      },
      update: (row, storage) => {
        const unusable = !storage.active || storage.total <= 0;
        const status = [
          storage.active ? null : "inactive",
          storage.total > 0 ? null : "no capacity",
        ]
          .filter(Boolean)
          .join(" · ");
        setText(row.__title, storage.storage);
        setText(row.__status, status);
        row.children[0].title = storage.storage + (status ? ` (${status})` : "");
        if (unusable) row.dataset.state = "inactive";
        else delete row.dataset.state;
        const fraction = unusable ? 0 : clamp(storage.used_fraction);
        setMeter(row.__fill, fraction);
        row.__meter.dataset.tone = unusable ? "" : toneFor(fraction) || "";
        setText(row.children[2], `${bytes(storage.used)} / ${bytes(storage.total)}`);
      },
    });

    const gpus = node.gpus || [];
    const chips = gpus.slice(0, 3).map((gpu) => {
      const lease = leaseForGpu(gpu);
      if (lease) {
        const chip = el("span", { class: "chip chip-warn", title: `${gpu.model} · leased to ${lease.instance}` }, [
          icon("gpu"),
          el("span", { text: gpu.model || gpu.id }),
          el("span", { class: "dim", text: `→ ${lease.instance}` }),
        ]);
        return chip;
      }
      return el("span", { class: "chip chip-ok", title: `${gpu.model} · available` }, [
        icon("gpu"),
        el("span", { text: gpu.model || gpu.id }),
      ]);
    });
    if (gpus.length > 3) {
      chips.push(el("span", { class: "chip chip-muted", text: `+${gpus.length - 3} more` }));
    }
    if (!chips.length) chips.push(el("span", { class: "chip chip-muted", text: "no GPU" }));
    refs.gpuChips.replaceChildren(...chips);
  },

  renderGpus() {
    const gpus = gpuRows();
    const mode = state.gpus && state.gpus.mode ? state.gpus.mode : "exclusive";
    setText(this.gpuMode, `${num(gpus.length)} · ${mode}`);
    if (!gpus.length) {
      this.gpuContainer.replaceChildren(
        el("p", { class: "preview-empty", text: state.errors.gpus || "No GPUs detected." }),
      );
      return;
    }
    reconcile(this.gpuContainer, gpus, {
      key: (gpu) => gpu.lease_id || gpu.id,
      create: () => buildGpuCard(),
      update: (card, gpu) => {
        const refs = card.__refs;
        setText(refs.model, gpu.model || gpu.id || "GPU");
        setText(refs.sub, String(gpu.lease_id || ""));
        const lease = leaseForGpu(gpu);
        const holders = Array.isArray(gpu.leases) && gpu.leases.length
          ? gpu.leases
          : (lease ? [lease] : []);
        refs.pill.dataset.state = holders.length ? "running" : "stopped";
        setText(refs.pill, holders.length ? (lease ? "leased" : "shared") : "free");
        renderVram(refs, gpu);
        const chips = [
          el("span", { class: "chip chip-gpu", text: String(gpu.vendor || "gpu") }),
          el("span", { class: "chip", text: `${num(gpu.device_count || 0)} dev` }),
          el("span", { class: "chip chip-muted", text: String(lease ? lease.mode : (holders[0] && holders[0].mode) || gpu.mode || mode) }),
        ];
        if (holders.length) {
          for (const row of holders) chips.push(holderChip(row));
        } else if (gpu.available === false) {
          chips.push(el("span", { class: "chip chip-danger", text: "unavailable" }));
        } else {
          chips.push(el("span", { class: "chip chip-ok", text: "available" }));
        }
        refs.meta.replaceChildren(...chips);
      },
    });
  },

  renderActivity() {
    const payload = state.operations;
    const operations = payload && Array.isArray(payload.operations) ? payload.operations : [];
    if (!operations.length) {
      this.activityContainer.replaceChildren(
        el("li", { class: "preview-empty", text: state.errors.operations || "No operations recorded yet." }),
      );
      return;
    }
    reconcile(this.activityContainer, operations.slice(0, 10), {
      key: (operation) => String(operation.id),
      create: () => buildActivityItem(),
      update: (item, operation) => {
        const refs = item.__refs;
        refs.dot.dataset.result = String(operation.result || "ok");
        setText(refs.action, operation.target ? `${operation.action} · ${operation.target}` : operation.action);
        setText(refs.detail, operation.detail || "");
        refs.detail.title = operation.detail || "";
        setText(refs.time, relTime(operation.ts));
      },
    });
  },
};

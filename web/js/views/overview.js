/*
 * Overview: fleet metrics, per-node capacity rings, the GPU fabric and a
 * compact operations feed.
 */

import { state } from "../store.js";
import { el, icon, reconcile, svgEl } from "../ui.js";
import {
  animateNumber,
  bytes,
  clamp,
  duration,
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
  card.append(
    el("div", { class: "gpu-head" }, [el("div", {}, [model, sub]), pill]),
    meta,
  );
  card.__refs = { model, sub, pill, meta };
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

function guestRows() {
  const payload = state.guests;
  return payload && Array.isArray(payload.guests) ? payload.guests : [];
}

function leaseForGpu(gpu) {
  if (gpu && gpu.lease) return gpu.lease;
  const match = gpuRows().find((row) => row.lease_id === (gpu && gpu.lease_id));
  return match && match.lease ? match.lease : null;
}

/* -- view ----------------------------------------------------------------- */
export const overviewView = {
  mounted: false,
  endpoints: [
    { name: "health", maxAgeMs: 5000 },
    { name: "instances", maxAgeMs: 5000 },
    { name: "nodes", maxAgeMs: 15000 },
    { name: "gpus", maxAgeMs: 20000 },
    { name: "guests", maxAgeMs: 20000 },
    { name: "volumes", maxAgeMs: 20000 },
    { name: "operations", maxAgeMs: 10000 },
  ],

  mount(root) {
    this.root = root;
    this.metricEls = {
      instances: buildMetric({ tone: "guest", label: "Instances", sub: "running / total" }),
      guests: buildMetric({ tone: null, label: "Cluster guests", sub: "containers incl. infra" }),
      gpus: buildMetric({ tone: "gpu", label: "GPU leases", sub: "leased / available" }),
      volumes: buildMetric({ tone: "vol", label: "Volumes", sub: "attached / known" }),
    };
    const metrics = root.querySelector('[data-slot="metrics"]');
    metrics.append(
      this.metricEls.instances,
      this.metricEls.guests,
      this.metricEls.gpus,
      this.metricEls.volumes,
    );

    this.nodeContainer = root.querySelector('[data-slot="nodes"]');
    this.gpuContainer = root.querySelector('[data-slot="gpus"]');
    this.activityContainer = root.querySelector('[data-slot="activity"]');
    this.gpuMode = root.querySelector('[data-slot="gpu-mode"]');
    this.actions = root.querySelector('[data-slot="overview-actions"]');
    this.update();
  },

  update() {
    if (!this.root) return;
    this.renderChrome();
    this.renderMetrics();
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

    this.fillMetric(this.metricEls.instances, running, `/ ${num(instances.length)}`, ratio(running, instances.length || 1));
    this.fillMetric(this.metricEls.guests, guestRows().length, "", null);
    this.fillMetric(this.metricEls.gpus, leased, `/ ${num(gpus.length)}`, ratio(leased, gpus.length || 1));
    this.fillMetric(
      this.metricEls.volumes,
      attached,
      `/ ${num(volumes.length)}`,
      ratio(attached, volumes.length || 1),
    );
  },

  fillMetric(metric, value, totalText, fraction) {
    if (!metric) return;
    animateNumber(metric.__value, value, (v) => num(v));
    setText(metric.__total, totalText);
    if (fraction === null || fraction === undefined) {
      metric.querySelector(".metric-meter").hidden = true;
    } else {
      setMeter(metric.__fill, fraction);
    }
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
    animateNumber(refs.cpu.__number, cpuFraction * 100, (v) => `${v.toFixed(v < 10 ? 1 : 0)}%`);
    setText(refs.cpu.__sub, `${num(node.maxcpu || 0)} cores`);
    refs.cpu.dataset.tone = toneFor(cpuFraction) || "cpu";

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
      el("span", {}, [el("b", { text: num(node.guests || 0) }), " guests"]),
      el("span", {}, ["up ", el("b", { text: duration(node.uptime) })]),
      el("span", {}, [el("b", { text: num((node.storages || []).length) }), " storages"]),
    );

    const storages = (node.storages || [])
      .filter((storage) => storage.active && Number(storage.total) > 0)
      .sort((a, b) => Number(b.used_fraction) - Number(a.used_fraction))
      .slice(0, 3);
    reconcile(refs.storages, storages, {
      key: (storage) => storage.storage,
      create: () => {
        const fill = el("div", { class: "meter-fill" });
        const row = el("div", { class: "storage-row" }, [
          el("span", { class: "storage-name" }),
          el("div", { class: "meter" }, [fill]),
          el("span", { class: "storage-nums" }),
        ]);
        row.__fill = fill;
        row.__meter = row.children[1];
        return row;
      },
      update: (row, storage) => {
        const fraction = clamp(storage.used_fraction);
        setText(row.children[0], storage.storage);
        setMeter(row.__fill, fraction);
        row.__meter.dataset.tone = toneFor(fraction) || "";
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
        refs.pill.dataset.state = lease ? "running" : "stopped";
        setText(refs.pill, lease ? "leased" : "free");
        const chips = [
          el("span", { class: "chip chip-gpu", text: String(gpu.vendor || "gpu") }),
          el("span", { class: "chip", text: `${num(gpu.device_count || 0)} dev` }),
          el("span", { class: "chip chip-muted", text: String(lease ? lease.mode : gpu.mode || mode) }),
        ];
        if (lease) {
          chips.push(el("span", { class: "chip chip-warn", text: `→ ${lease.instance}` }));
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

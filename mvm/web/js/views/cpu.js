/*
 * CPU view: what every core of the host is doing, right now.
 *
 * The numbers come from the API's own /proc sampler (`GET /v1/cpu`, see
 * mvm/cpu.py): one sample per second, per core, with a rolling history the
 * server keeps even while nobody is looking.  Because the whole point of this
 * screen is watching, the view declares `tickMs` and the shell polls it once a
 * second instead of the panel's usual 2.5 s.
 *
 * Three drawings share one history:
 *   - the core wall: stacked busy bars, clock, and the thread each core last
 *     ran (per-core attribution is "last seen", the kernel does not tell us
 *     more than that);
 *   - a scrolling heatmap, one row per core, so a spinning core stands out;
 *   - the aggregate line with iowait on top.
 */

import { state } from "../store.js";
import { el, icon, reconcile } from "../ui.js";
import { clamp, heatColor, num, pct, setText, toneFor } from "../format.js";

const HISTORY_CAP = 300;

/* -- canvas helpers ------------------------------------------------------- */
function fitCanvas(canvas) {
  const rect = canvas.getBoundingClientRect();
  const width = Math.round(rect.width);
  const height = Math.round(rect.height);
  if (width < 2 || height < 2) return null;
  const scale = Math.min(window.devicePixelRatio || 1, 2);
  if (canvas.width !== Math.round(width * scale) || canvas.height !== Math.round(height * scale)) {
    canvas.width = Math.round(width * scale);
    canvas.height = Math.round(height * scale);
  }
  const ctx = canvas.getContext("2d");
  if (!ctx) return null;
  ctx.setTransform(scale, 0, 0, scale, 0, 0);
  ctx.clearRect(0, 0, width, height);
  return { ctx, width, height };
}

function cssColor(name, fallback) {
  const value = getComputedStyle(document.documentElement).getPropertyValue(name);
  return value && value.trim() ? value.trim() : fallback;
}

/* -- local history -------------------------------------------------------- */
const history = {
  step_ms: 1000,
  cores: [],
  total: [],
  iowait: [],
  irq: [],
};

let lastStamp = 0;
let refs = null;
let drawFrame = 0;

function resetHistory() {
  history.step_ms = 1000;
  history.cores = [];
  history.total = [];
  history.iowait = [];
  history.irq = [];
  lastStamp = 0;
}

function adoptServerHistory(source) {
  const columns = Number(source.columns) || 0;
  history.step_ms = Number(source.step_ms) || 1000;
  history.cores = (source.cores || []).map((series) => series.slice(-HISTORY_CAP));
  history.total = (source.total || []).slice(-HISTORY_CAP);
  history.iowait = (source.iowait || []).slice(-HISTORY_CAP);
  history.irq = (source.irq || []).slice(-HISTORY_CAP);
  if (!columns) history.cores = [];
}

function appendSample(data) {
  const cores = Array.isArray(data.cores) ? data.cores : [];
  const total = data.total || {};
  while (history.cores.length < cores.length) history.cores.push([]);
  if (history.cores.length > cores.length) history.cores.length = cores.length;
  for (const core of cores) {
    const series = history.cores[core.id] || (history.cores[core.id] = []);
    series.push(Math.round(clamp(core.usage) * 100));
    if (series.length > HISTORY_CAP) series.shift();
  }
  const push = (list, value) => {
    list.push(Math.round(clamp(value) * 100));
    if (list.length > HISTORY_CAP) list.shift();
  };
  push(history.total, total.usage || 0);
  push(history.iowait, total.iowait || 0);
  push(history.irq, total.irq || 0);
}

/* -- builders ------------------------------------------------------------- */
function buildMetric(label) {
  const value = el("span", { class: "cpu-metric-value" });
  const sub = el("p", { class: "metric-sub" });
  const fill = el("div", { class: "meter-fill" });
  const meter = el("div", { class: "meter" }, [fill]);
  const box = el("div", { class: "metric cpu-metric" }, [
    el("p", { class: "metric-label", text: label }),
    el("p", { class: "metric-value" }, [value]),
    sub,
    el("div", { class: "metric-meter" }, [meter]),
  ]);
  return { box, value, sub, fill, meter };
}

function buildCore() {
  const id = el("span", { class: "core-id" });
  const value = el("span", { class: "core-pct" });
  const segments = {
    user: el("span", { class: "core-seg core-seg-user" }),
    system: el("span", { class: "core-seg core-seg-system" }),
    irq: el("span", { class: "core-seg core-seg-irq" }),
    iowait: el("span", { class: "core-seg core-seg-iowait" }),
  };
  const track = el("div", { class: "core-bar" }, [
    segments.user,
    segments.system,
    segments.irq,
    segments.iowait,
  ]);
  const freq = el("span", { class: "core-freq" });
  const proc = el("span", { class: "core-proc" });
  const node = el("article", { class: "core" }, [
    el("div", { class: "core-head" }, [id, value]),
    track,
    el("div", { class: "core-foot" }, [freq, proc]),
  ]);
  node.__parts = { id, value, segments, track, freq, proc };
  return node;
}

function updateCore(node, core) {
  const parts = node.__parts;
  setText(parts.id, core.id);
  setText(parts.value, pct(core.usage));
  node.dataset.tone = toneFor(core.usage) || "calm";
  for (const [name, segment] of Object.entries(parts.segments)) {
    segment.style.width = `${(clamp(core[name]) * 100).toFixed(2)}%`;
  }
  setText(parts.freq, core.freq_mhz ? `${(core.freq_mhz / 1000).toFixed(2)} GHz` : "—");
  const busyWith = core.proc || (core.usage > 0.02 ? "…" : "idle");
  setText(parts.proc, busyWith);
  parts.proc.title = core.proc
    ? `last thread seen on this core: ${core.proc}${core.pid ? ` (${core.pid})` : ""}`
    : "no recent thread on this core";
  node.title = [
    `CPU ${core.id}`,
    `busy ${pct(core.usage, 1)}`,
    `user ${pct(core.user, 1)}`,
    `system ${pct(core.system, 1)}`,
    `irq ${pct(core.irq, 1)}`,
    `iowait ${pct(core.iowait, 1)}`,
    core.freq_mhz ? `clock ${(core.freq_mhz / 1000).toFixed(2)} GHz` : null,
    core.proc ? `last thread ${core.proc}` : null,
  ]
    .filter(Boolean)
    .join(" · ");
}

function buildProc() {
  const comm = el("span", { class: "cpu-proc-name" });
  const meta = el("span", { class: "cpu-proc-meta" });
  const value = el("span", { class: "cpu-proc-value" });
  const fill = el("div", { class: "cpu-proc-fill" });
  const node = el("li", { class: "cpu-proc" }, [
    el("div", { class: "cpu-proc-head" }, [comm, value]),
    el("div", { class: "cpu-proc-bar" }, [fill]),
    el("div", { class: "cpu-proc-foot" }, [meta]),
  ]);
  node.__parts = { comm, meta, value, fill };
  return node;
}

function coreUsage(coreId) {
  const cores = (state.cpu && state.cpu.cores) || [];
  const found = cores.find((core) => core.id === coreId);
  return found ? clamp(found.usage) : 0;
}

function updateProc(node, proc) {
  const parts = node.__parts;
  const label = proc.cmdline ? proc.cmdline.split(" ")[0] : proc.comm;
  setText(parts.comm, proc.comm);
  node.title = proc.cmdline || proc.comm;
  setText(parts.value, `${(proc.cpu * 100).toFixed(0)}%`);
  // The chip is the core it last ran on, tinted on the same heat ramp as that
  // core in the wall above -- the only label this row needs.
  const chips = [];
  if (Number.isFinite(proc.core)) {
    chips.push(
      el("span", {
        class: "cpu-proc-core",
        text: `cpu ${proc.core}`,
        style: { color: heatColor(coreUsage(proc.core), { alpha: 1, floor: 0.35 }) },
      }),
    );
  }
  parts.meta.replaceChildren(...chips);
  parts.meta.title = label;
  parts.fill.style.width = `${(clamp(proc.cpu) * 100).toFixed(1)}%`;
  parts.fill.dataset.tone = proc.cpu >= 0.9 ? "danger" : proc.cpu >= 0.5 ? "warn" : "";
}

/* -- drawings ------------------------------------------------------------- */
function drawHeatmap() {
  if (!refs || !refs.heat) return;
  const surface = fitCanvas(refs.heat);
  if (!surface) return;
  const { ctx, width, height } = surface;
  const rows = history.cores.length;
  const columns = history.cores[0] ? history.cores[0].length : 0;
  const gutter = 26;
  const padTop = 2;
  const padBottom = 16;
  const gridHeight = height - padTop - padBottom;
  const inkSubtle = cssColor("--ink-subtle", "#4d4d4d");
  const line = cssColor("--line", "#e0e0e0");

  ctx.font = "10px " + cssColor("--font-mono", "monospace");
  ctx.textBaseline = "middle";

  if (!rows || !columns) {
    ctx.fillStyle = inkSubtle;
    ctx.fillText("waiting for samples…", gutter + 6, height / 2);
    return;
  }

  const cellWidth = (width - gutter) / HISTORY_CAP;
  const cellHeight = gridHeight / rows;
  // Newest sample sits at the right edge; older ones fall away to the left.
  const offset = gutter + (HISTORY_CAP - columns) * cellWidth;
  const labelEvery = rows > 24 ? 4 : 2;

  for (let row = 0; row < rows; row += 1) {
    const series = history.cores[row];
    const y = padTop + row * cellHeight;
    for (let column = 0; column < columns; column += 1) {
      const value = (series[column] || 0) / 100;
      if (value <= 0.005) continue;
      ctx.fillStyle = heatColor(value);
      // Overlap by a pixel: fractional cell geometry otherwise leaves hairline
      // seams between rows on some device-pixel ratios.
      ctx.fillRect(
        Math.floor(offset + column * cellWidth),
        Math.floor(y),
        Math.ceil(cellWidth) + 1,
        Math.ceil(cellHeight) + 1,
      );
    }
    if (row % labelEvery === 0) {
      ctx.fillStyle = inkSubtle;
      ctx.fillText(String(row), 2, y + cellHeight / 2);
    }
  }

  // Time axis: the window is whatever the server kept, capped at 5 minutes.
  ctx.fillStyle = line;
  ctx.fillRect(gutter, height - padBottom, width - gutter, 1);
  ctx.fillStyle = inkSubtle;
  ctx.textBaseline = "top";
  const windowMs = columns * history.step_ms;
  const span = Math.max(1, Math.round(windowMs / 60000));
  ctx.fillText(`-${span}m`, gutter, height - padBottom + 3);
  ctx.textAlign = "right";
  ctx.fillText("now", width, height - padBottom + 3);
  ctx.textAlign = "left";
}

function drawTotal() {
  if (!refs || !refs.total) return;
  const surface = fitCanvas(refs.total);
  if (!surface) return;
  const { ctx, width, height } = surface;
  const line = cssColor("--line", "#e0e0e0");
  const inkSubtle = cssColor("--ink-subtle", "#4d4d4d");
  const brand = cssColor("--brand", "#0066cc");
  const danger = cssColor("--danger", "#b1380b");
  const padLeft = 34;
  const padTop = 6;
  const padBottom = 16;
  const plotWidth = width - padLeft - 4;
  const plotHeight = height - padTop - padBottom;

  ctx.font = "10px " + cssColor("--font-mono", "monospace");

  // Grid: 25 / 50 / 75 / 100 %.
  ctx.strokeStyle = line;
  ctx.fillStyle = inkSubtle;
  ctx.lineWidth = 1;
  ctx.textAlign = "right";
  ctx.textBaseline = "middle";
  for (const fraction of [0, 0.25, 0.5, 0.75, 1]) {
    const y = padTop + plotHeight * (1 - fraction);
    ctx.beginPath();
    ctx.moveTo(padLeft, Math.round(y) + 0.5);
    ctx.lineTo(width - 4, Math.round(y) + 0.5);
    ctx.strokeStyle = line;
    ctx.globalAlpha = fraction === 0 ? 0.9 : 0.4;
    ctx.stroke();
    ctx.globalAlpha = 1;
    ctx.fillText(`${Math.round(fraction * 100)}%`, padLeft - 6, y);
  }

  const total = history.total;
  if (!total.length) return;
  const step = plotWidth / (HISTORY_CAP - 1);
  const offset = plotWidth - (total.length - 1) * step;
  const xFor = (index) => padLeft + offset + index * step;
  const yFor = (value) => padTop + plotHeight * (1 - clamp(value / 100));

  // Area under the aggregate line.
  const gradient = ctx.createLinearGradient(0, padTop, 0, padTop + plotHeight);
  gradient.addColorStop(0, "rgba(0, 102, 204, 0.30)");
  gradient.addColorStop(1, "rgba(0, 102, 204, 0.02)");
  ctx.beginPath();
  ctx.moveTo(xFor(0), padTop + plotHeight);
  total.forEach((value, index) => ctx.lineTo(xFor(index), yFor(value)));
  ctx.lineTo(xFor(total.length - 1), padTop + plotHeight);
  ctx.closePath();
  ctx.fillStyle = gradient;
  ctx.fill();

  ctx.beginPath();
  total.forEach((value, index) => {
    const x = xFor(index);
    const y = yFor(value);
    if (index === 0) ctx.moveTo(x, y);
    else ctx.lineTo(x, y);
  });
  ctx.strokeStyle = brand;
  ctx.lineWidth = 1.6;
  ctx.stroke();

  // iowait rides on top: it is invisible in an average but very visible here.
  if (history.iowait.some((value) => value > 0)) {
    ctx.beginPath();
    history.iowait.forEach((value, index) => {
      const x = xFor(index);
      const y = yFor(value);
      if (index === 0) ctx.moveTo(x, y);
      else ctx.lineTo(x, y);
    });
    ctx.strokeStyle = danger;
    ctx.globalAlpha = 0.75;
    ctx.lineWidth = 1.2;
    ctx.setLineDash([3, 3]);
    ctx.stroke();
    ctx.setLineDash([]);
    ctx.globalAlpha = 1;
  }

  ctx.fillStyle = inkSubtle;
  ctx.textAlign = "right";
  ctx.textBaseline = "top";
  ctx.fillText("now", width - 4, height - padBottom + 3);
}

function scheduleDraw() {
  if (drawFrame) return;
  drawFrame = window.requestAnimationFrame(() => {
    drawFrame = 0;
    drawHeatmap();
    drawTotal();
  });
}

/* -- view ----------------------------------------------------------------- */
function renderPlaceholder(section, { tone = "waiting", title, text }) {
  const wall = section.querySelector('[data-slot="core-wall"]');
  if (!wall) return;
  if (wall.dataset.state === tone) {
    const line = wall.querySelector(".empty-text");
    if (line) line.textContent = text;
    return;
  }
  wall.dataset.state = tone;
  wall.replaceChildren(
    el("div", { class: "empty" }, [
      el("span", { class: "empty-icon" }, [icon(tone === "error" ? "alert" : "cpu")]),
      el("p", { class: "empty-title", text: title }),
      el("p", { class: "empty-text", text }),
    ]),
  );
}

export const cpuView = {
  // Drag the shell's fast tick down to 1 s: watching cores is the point.
  tickMs: 1000,
  endpoints: [
    { name: "cpu", maxAgeMs: 1000 },
    // Cheap, and without it the masthead link state never leaves "connecting"
    // (the shell only polls the active view's endpoints).
    { name: "health", maxAgeMs: 10000 },
  ],

  mount(section) {
    const wallSlot = section.querySelector('[data-slot="core-wall"]');
    const metricsSlot = section.querySelector('[data-slot="cpu-metrics"]');
    const procsSlot = section.querySelector('[data-slot="cpu-procs"]');
    const heat = section.querySelector('[data-slot="cpu-heatmap"]');
    const total = section.querySelector('[data-slot="cpu-total"]');

    const busy = buildMetric("Busy");
    const clock = buildMetric("Average clock");
    const load = buildMetric("Load average");
    const heatMetric = buildMetric("Package");

    metricsSlot.replaceChildren(busy.box, clock.box, load.box, heatMetric.box);

    refs = {
      wall: wallSlot,
      procs: procsSlot,
      heat,
      total,
      hint: section.querySelector('[data-slot="cpu-hint"]'),
      summary: section.querySelector('[data-slot="cpu-summary"]'),
      metrics: { busy, clock, load, heatMetric },
    };

    resetHistory();
    // The first fetch should carry the server's rolling history so the heatmap
    // is not empty on arrival; later polls only need the newest sample.
    state.cpuWantHistory = true;

    window.addEventListener("resize", scheduleDraw);
  },

  activate() {
    scheduleDraw();
  },

  update() {
    if (!refs) return;
    const data = state.cpu;
    if (!data) {
      const failure = state.errors.cpu;
      renderPlaceholder(document.getElementById("view-cpu"), {
        tone: failure ? "error" : "waiting",
        title: failure ? "No per-core data" : "Waiting for the first sample",
        text: failure || "the panel is sampling /proc/stat now",
      });
      return;
    }
    if (refs.wall.dataset.state) {
      refs.wall.dataset.state = "";
      refs.wall.replaceChildren();
    }

    if (data.history && Array.isArray(data.history.cores)) {
      adoptServerHistory(data.history);
      state.cpuWantHistory = false;
    }
    if (data.at && data.at !== lastStamp) {
      lastStamp = data.at;
      appendSample(data);
    }

    const cores = Array.isArray(data.cores) ? data.cores : [];
    reconcile(refs.wall, cores, {
      key: (core) => core.id,
      create: buildCore,
      update: updateCore,
    });

    const total = data.total || {};
    const load = data.load || {};
    const temperature = data.temperature || null;

    setText(refs.metrics.busy.value, pct(total.usage));
    setText(
      refs.metrics.busy.sub,
      `${num(data.core_count)} cores · user ${pct(total.user)} · system ${pct(total.system)}`,
    );
    refs.metrics.busy.fill.style.width = `${(clamp(total.usage) * 100).toFixed(1)}%`;
    refs.metrics.busy.meter.dataset.tone = toneFor(total.usage) || "";

    const clock = total.freq_mhz;
    setText(refs.metrics.clock.value, clock ? `${(clock / 1000).toFixed(2)} GHz` : "—");
    setText(
      refs.metrics.clock.sub,
      total.freq_mhz_max ? `fastest core ${(total.freq_mhz_max / 1000).toFixed(2)} GHz` : "clock unavailable",
    );
    refs.metrics.clock.fill.style.width = total.freq_mhz_max
      ? `${((clock || 0) / total.freq_mhz_max * 100).toFixed(1)}%`
      : "0%";
    refs.metrics.clock.meter.dataset.tone = "";

    const loadOne = Number.isFinite(load.avg1) ? load.avg1 : null;
    setText(refs.metrics.load.value, loadOne === null ? "—" : loadOne.toFixed(2));
    setText(
      refs.metrics.load.sub,
      `${num(load.running)} runnable · ${num(load.threads)} threads · 5m ${(load.avg5 ?? 0).toFixed(2)}`,
    );
    const loadShare = data.core_count && loadOne !== null ? clamp(loadOne / data.core_count) : 0;
    refs.metrics.load.fill.style.width = `${(loadShare * 100).toFixed(1)}%`;
    refs.metrics.load.meter.dataset.tone =
      loadShare >= 1 ? "danger" : loadShare >= 0.8 ? "warn" : "";

    setText(
      refs.metrics.heatMetric.value,
      temperature && Number.isFinite(temperature.celsius)
        ? `${temperature.celsius.toFixed(1)}°C`
        : "—",
    );
    setText(
      refs.metrics.heatMetric.sub,
      temperature ? `${temperature.label} · iowait ${pct(total.iowait, 1)}` : `iowait ${pct(total.iowait, 1)}`,
    );
    const celsiusShare = temperature ? clamp((temperature.celsius - 30) / 70) : 0;
    refs.metrics.heatMetric.fill.style.width = `${(celsiusShare * 100).toFixed(1)}%`;
    refs.metrics.heatMetric.meter.dataset.tone =
      celsiusShare >= 0.85 ? "danger" : celsiusShare >= 0.65 ? "warn" : "";

    const procs = Array.isArray(data.procs) ? data.procs : [];
    if (procs.length) {
      reconcile(refs.procs, procs, {
        key: (proc) => proc.pid,
        create: buildProc,
        update: updateProc,
      });
    } else {
      refs.procs.replaceChildren(
        el("li", { class: "cpu-proc-empty", text: "no busy threads in the last sample" }),
      );
    }

    setText(refs.hint, `${num(data.core_count)} cores · ${data.elapsed_ms || 0} ms window · 1 s`);
    setText(
      refs.summary,
      data.node ? `${data.node} · sampled ${new Date(data.at * 1000).toLocaleTimeString()}` : "",
    );

    scheduleDraw();
  },
};

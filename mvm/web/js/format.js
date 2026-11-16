/*
 * Formatting helpers shared by every view.
 * Everything here is pure (plus one WeakMap for numeric tweens), so views can
 * call it freely during a poll without leaking state.
 */

const NUMBER_STATE = new WeakMap();

export function prefersReducedMotion() {
  return (
    typeof window !== "undefined" &&
    window.matchMedia &&
    window.matchMedia("(prefers-reduced-motion: reduce)").matches
  );
}

export function clamp(value, min = 0, max = 1) {
  const n = Number(value);
  if (!Number.isFinite(n)) return min;
  return Math.min(max, Math.max(min, n));
}

export function num(value) {
  const n = Number(value);
  if (!Number.isFinite(n)) return "—";
  return Math.round(n).toLocaleString("en-US");
}

export function bytes(value, digits = 1) {
  const n = Number(value);
  if (!Number.isFinite(n) || n <= 0) return "0 B";
  const units = ["B", "KB", "MB", "GB", "TB", "PB"];
  let index = 0;
  let scaled = n;
  while (scaled >= 1024 && index < units.length - 1) {
    scaled /= 1024;
    index += 1;
  }
  const places = index === 0 || scaled >= 100 ? 0 : digits;
  return `${scaled.toFixed(places)} ${units[index]}`;
}

export function pct(fraction, digits = 0) {
  const n = Number(fraction);
  if (!Number.isFinite(n)) return "—";
  return `${(clamp(n) * 100).toFixed(digits)}%`;
}

export function ratio(value, total) {
  const v = Number(value);
  const t = Number(total);
  if (!Number.isFinite(v) || !Number.isFinite(t) || t <= 0) return 0;
  return clamp(v / t);
}

export function relTime(value) {
  if (value === null || value === undefined) return "—";
  const stamp =
    value instanceof Date
      ? value.getTime()
      : typeof value === "number"
        ? value
        : Date.parse(String(value));
  if (!Number.isFinite(stamp)) return "—";
  const seconds = Math.round((Date.now() - stamp) / 1000);
  if (seconds < 5) return "just now";
  if (seconds < 60) return `${seconds}s ago`;
  const minutes = Math.round(seconds / 60);
  if (minutes < 60) return `${minutes}m ago`;
  const hours = Math.round(minutes / 60);
  if (hours < 24) return `${hours}h ago`;
  const days = Math.round(hours / 24);
  if (days < 30) return `${days}d ago`;
  return new Date(stamp).toISOString().slice(0, 10);
}

export function duration(seconds) {
  const n = Number(seconds);
  if (!Number.isFinite(n) || n <= 0) return "—";
  const days = Math.floor(n / 86400);
  const hours = Math.floor((n % 86400) / 3600);
  const minutes = Math.floor((n % 3600) / 60);
  if (days > 0) return `${days}d ${hours}h`;
  if (hours > 0) return `${hours}h ${minutes}m`;
  if (minutes > 0) return `${minutes}m`;
  return `${Math.round(n)}s`;
}

export function shortId(value, max = 8) {
  const text = String(value ?? "");
  if (text.length <= max) return text;
  return `${text.slice(0, max)}…`;
}

/** Assign textContent only when it actually changes (avoids layout churn). */
export function setText(node, text) {
  if (!node) return;
  const next = String(text);
  if (node.textContent !== next) node.textContent = next;
}

/** Progressively tween a number rendered inside `node`. */
export function animateNumber(node, target, format = (v) => String(Math.round(v)), durationMs = 650) {
  if (!node) return;
  const value = Number(target);
  if (!Number.isFinite(value)) {
    setText(node, typeof format === "function" ? format(0) : "—");
    return;
  }
  const state = NUMBER_STATE.get(node) || { value: null, frame: 0 };
  NUMBER_STATE.set(node, state);
  if (state.frame) cancelAnimationFrame(state.frame);

  const previous = state.value;
  state.value = value;
  if (previous === null || previous === value || prefersReducedMotion()) {
    setText(node, format(value));
    return;
  }
  const started = performance.now();
  const step = (now) => {
    const progress = Math.min(1, (now - started) / durationMs);
    const eased = 1 - Math.pow(1 - progress, 3);
    setText(node, format(previous + (value - previous) * eased));
    if (progress < 1) {
      state.frame = requestAnimationFrame(step);
    } else {
      state.frame = 0;
      setText(node, format(value));
    }
  };
  state.frame = requestAnimationFrame(step);
}

const RING_RADIUS = 46;
const RING_CIRCUMFERENCE = 2 * Math.PI * RING_RADIUS;

export function ringGeometry() {
  return { radius: RING_RADIUS, circumference: RING_CIRCUMFERENCE };
}

/** Update an SVG ring's filled fraction (0..1) with a CSS transition. */
export function setRing(circle, fraction) {
  if (!circle) return;
  if (!circle.dataset.ready) {
    circle.style.strokeDasharray = String(RING_CIRCUMFERENCE);
    circle.dataset.ready = "1";
  }
  circle.style.strokeDashoffset = String(RING_CIRCUMFERENCE * (1 - clamp(fraction)));
}

export function setMeter(fill, fraction) {
  if (!fill) return;
  fill.style.width = `${(clamp(fraction) * 100).toFixed(2)}%`;
}

/* -- heat ramp -------------------------------------------------------------
 * One colour scale for "how busy": brand blue at idle, teal, amber, red at
 * saturation. The CPU heatmap, the core wall and every per-pod meter use it, so
 * a colour means the same thing everywhere on the panel.
 */
const HEAT_STOPS = [
  [0.0, [0, 102, 204]],
  [0.3, [0, 168, 190]],
  [0.55, [232, 182, 0]],
  [0.8, [222, 82, 20]],
  [1.0, [176, 0, 32]],
];

export function heatRgb(fraction) {
  const t = clamp(fraction);
  let lower = HEAT_STOPS[0];
  let upper = HEAT_STOPS[HEAT_STOPS.length - 1];
  for (let index = 1; index < HEAT_STOPS.length; index += 1) {
    if (t <= HEAT_STOPS[index][0]) {
      lower = HEAT_STOPS[index - 1];
      upper = HEAT_STOPS[index];
      break;
    }
  }
  const span = upper[0] - lower[0] || 1;
  const ratio = clamp((t - lower[0]) / span);
  return lower[1].map((channel, index) =>
    Math.round(channel + (upper[1][index] - channel) * ratio),
  );
}

/**
 * Heat colour for a 0..1 fraction.
 *
 * `alpha` defaults to the heatmap ramp (idle fades into the surface). Pass a
 * number for solid fills, and `floor` to keep a low-but-real value visible.
 */
export function heatColor(fraction, { alpha = null, floor = 0 } = {}) {
  const t = clamp(Math.max(Number(fraction) || 0, floor));
  const [r, g, b] = heatRgb(t);
  const a = alpha === null ? (t <= 0.005 ? 0 : 0.05 + 0.95 * Math.pow(t, 0.85)) : alpha;
  return a === 1
    ? `rgb(${r}, ${g}, ${b})`
    : `rgba(${r}, ${g}, ${b}, ${Number(a).toFixed(3)})`;
}

export function toneFor(fraction) {
  if (fraction >= 0.9) return "danger";
  if (fraction >= 0.72) return "warn";
  return null;
}

export function plural(count, singular, pluralForm) {
  return Number(count) === 1 ? singular : pluralForm || `${singular}s`;
}

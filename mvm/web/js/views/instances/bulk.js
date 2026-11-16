/*
 * Bulk lifecycle runner: selection actions issued **sequentially**, with a
 * progress dialog and a per-item result.
 *
 * The panel can hold hundreds of instances; firing 50 parallel lifecycle POSTs
 * at Proxmox would saturate the API and produce an unreadable wall of toasts.
 * Instead one request runs at a time, the dialog reports each item, and the
 * queue can be stopped after the request that is already in flight.
 *
 * Demo mode is refused here as well as in the view: the synthetic instances are
 * never sent to a write endpoint.
 */

import { el, icon, toast, confirmDialog, openModal } from "../../ui.js";
import * as api from "../../api.js";
import { isDemo } from "../../demo.js";

const ACTION_LABELS = { start: "Start", stop: "Stop", restart: "Restart", destroy: "Destroy" };
const STATUS_TEXT = {
  queued: "queued",
  running: "working…",
  ok: "done",
  error: "failed",
  skipped: "skipped",
};

function describeResult(action, payload) {
  if (!payload) return "";
  if (action === "destroy") {
    return payload.container_present === false ? "container removed" : "";
  }
  return payload.state || payload.status || (payload.vmid ? `vmid ${payload.vmid}` : "");
}

function plural(count, word) {
  return `${count} ${word}${count === 1 ? "" : "s"}`;
}

/* -- destroy confirmation -------------------------------------------------- */
export function confirmBulkDestroy(names) {
  const count = names.length;
  const preview = names.slice(0, 6).join(", ") + (count > 6 ? `, +${count - 6} more` : "");
  return confirmDialog({
    title: `Destroy ${plural(count, "instance")}?`,
    description: preview,
    note: "Containers and their mvm records are removed. Attached volumes survive. This cannot be undone.",
    confirmLabel: count === 1 ? "Destroy instance" : `Destroy ${count} instances`,
    danger: true,
    requireText: `destroy ${count}`,
  });
}

/* -- progress dialog ------------------------------------------------------ */
function openProgressDialog(action, names, controller) {
  const label = ACTION_LABELS[action] || action;
  const barFill = el("span", { class: "bulk-bar-fill" });
  const bar = el("div", { class: "bulk-bar", attrs: { role: "progressbar", "aria-valuemin": "0", "aria-valuemax": String(names.length), "aria-valuenow": "0" } }, [barFill]);
  const summary = el("p", { class: "bulk-summary", attrs: { role: "status", "aria-live": "polite" } }, [`0 / ${names.length} · waiting`]);
  const list = el("ol", { class: "bulk-list" });
  const items = new Map();

  for (const name of names) {
    const status = el("span", { class: "bulk-item-status", attrs: { "aria-hidden": "true" } }, [icon("clock")]);
    const nameNode = el("span", { class: "bulk-item-name", text: name });
    const detail = el("span", { class: "bulk-item-detail" });
    const node = el("li", { class: "bulk-item", dataset: { status: "queued" } }, [status, nameNode, detail]);
    items.set(name, { node, status, detail });
    list.append(node);
  }

  const modal = openModal({
    title: `${label} ${plural(names.length, "instance")}`,
    subtitle: "Runs one request at a time in the order shown. Closing this dialog does not cancel it.",
    size: "sm",
    content: [
      bar,
      summary,
      el("div", { class: "bulk-scroll" }, [list]),
      el("p", { class: "bulk-hint", text: "You can stop after the request that is already in flight." }),
    ],
    actions: [
      { label: "Stop after current", className: "js-bulk-cancel" },
      { label: "Close", className: "js-bulk-close" },
    ],
  });

  const cancelButton = modal.card.querySelector(".js-bulk-cancel");
  const closeButton = modal.card.querySelector(".js-bulk-close");
  if (cancelButton) {
    cancelButton.addEventListener("click", () => {
      controller.cancelled = true;
      cancelButton.disabled = true;
      cancelButton.textContent = "Stopping…";
    });
  }
  if (closeButton) closeButton.addEventListener("click", () => modal.close());

  let done = 0;
  let ok = 0;
  let failed = 0;

  function update(counts) {
    barFill.style.width = `${names.length ? Math.round((counts.done / names.length) * 100) : 0}%`;
    bar.setAttribute("aria-valuenow", String(counts.done));
    const parts = [`${counts.done} / ${names.length}`];
    if (counts.ok) parts.push(`${counts.ok} done`);
    if (counts.failed) parts.push(`${counts.failed} failed`);
    if (counts.skipped) parts.push(`${counts.skipped} skipped`);
    summary.textContent = parts.join(" · ");
  }

  return {
    mark(name, status, detailText = "") {
      const item = items.get(name);
      if (!item) return;
      item.node.dataset.status = status;
      item.status.replaceChildren(icon(status === "ok" ? "check" : status === "error" ? "alert" : status === "skipped" ? "chevron" : "clock"));
      item.detail.textContent = STATUS_TEXT[status] === "failed" ? detailText || "failed" : detailText || STATUS_TEXT[status];
      if (status === "ok") ok += 1;
      if (status === "error") failed += 1;
      if (status !== "queued" && status !== "running") done += 1;
      update({ done, ok, failed, skipped: 0 });
      item.node.scrollIntoView({ block: "nearest" });
    },
    finish(results) {
      const failedNames = results.filter((result) => result.status === "error").map((result) => result.name);
      const skipped = results.filter((result) => result.status === "skipped").length;
      done = results.length;
      ok = results.filter((result) => result.status === "ok").length;
      failed = failedNames.length;
      update({ done, ok, failed, skipped });
      summary.textContent += failedNames.length ? ` · ${failedNames.length} failed` : " · complete";
      if (cancelButton) cancelButton.hidden = true;
      if (closeButton) {
        closeButton.classList.add("btn-primary");
        closeButton.focus({ preventScroll: true });
      }
      return { ok, failedNames, skipped };
    },
    close() {
      modal.close();
    },
  };
}

/* -- sequential runner ---------------------------------------------------- */
async function runQueue(action, names, controller, progress) {
  const results = [];
  for (const name of names) {
    if (controller.cancelled) {
      progress.mark(name, "skipped");
      results.push({ name, status: "skipped" });
      continue;
    }
    progress.mark(name, "running");
    try {
      const encoded = encodeURIComponent(name);
      const payload =
        action === "destroy"
          ? await api.del(`instances/${encoded}`, { timeout: 240000 })
          : await api.post(`instances/${encoded}/${action}`, {}, { timeout: 180000 });
      progress.mark(name, "ok", describeResult(action, payload));
      results.push({ name, status: "ok", payload });
    } catch (error) {
      const message = error && error.message ? error.message : String(error);
      progress.mark(name, "error", message);
      results.push({ name, status: "error", error: message });
    }
  }
  return results;
}

/**
 * Run one bulk action over `names`, strictly sequentially.
 * Resolves to `{ ok, failedNames, skipped, cancelled }`; never throws for
 * per-item failures.
 */
export async function executeBulk(action, names) {
  const unique = Array.from(new Set(names));
  if (!unique.length) return { ok: 0, failedNames: [], skipped: 0, cancelled: false };

  if (isDemo()) {
    toast("Demo mode — writes are disabled", {
      tone: "warn",
      detail: `${ACTION_LABELS[action] || action} was not sent: ${plural(unique.length, "synthetic instance")} stay untouched.`,
      timeout: 6500,
    });
    return { ok: 0, failedNames: [], skipped: unique.length, cancelled: false, demo: true };
  }

  if (action === "destroy") {
    const confirmed = await confirmBulkDestroy(unique);
    if (!confirmed) return { ok: 0, failedNames: [], skipped: unique.length, cancelled: true };
  }

  const controller = { cancelled: false };
  const progress = openProgressDialog(action, unique, controller);
  const results = await runQueue(action, unique, controller, progress);
  const summary = progress.finish(results);
  const cancelled = controller.cancelled && results.some((result) => result.status === "skipped");

  if (summary.failedNames.length) {
    toast(`${ACTION_LABELS[action]}: ${summary.ok} done, ${summary.failedNames.length} failed`, {
      tone: "error",
      detail: summary.failedNames.slice(0, 4).join(", ") + (summary.failedNames.length > 4 ? "…" : ""),
      timeout: 8000,
    });
  } else if (!cancelled) {
    toast(`${ACTION_LABELS[action]}: ${plural(summary.ok, "instance")}`, {
      tone: "ok",
      detail: cancelled ? "queue stopped by user" : undefined,
    });
  }

  return { ok: summary.ok, failedNames: summary.failedNames, skipped: summary.skipped, cancelled };
}

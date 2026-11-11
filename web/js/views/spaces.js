/*
 * Spaces: Cua Spaces containers. A Space is one Proxmox LXC created through
 * the mvm `/v1/spaces` API (Cua drives it through cua-runtime-proxmox), so it
 * lives in the `spaces` table rather than the instance ledger.
 *
 * The view answers "what Cua Spaces exist right now, where, and can other
 * devices open them": endpoint, published relay URL, disk/memory and volumes.
 */

import { state, refreshNow } from "../store.js";
import { el, icon, reconcile, emptyState, toast, confirmDialog } from "../ui.js";
import { num, relTime } from "../format.js";
import * as api from "../api.js";

function spaceRows() {
  const payload = state.spaces;
  const rows = payload && Array.isArray(payload.spaces) ? payload.spaces : [];
  return rows.slice().sort((a, b) => Number(a.vmid) - Number(b.vmid));
}

function pad(index) {
  return String(index + 1).padStart(2, "0");
}

function buildRow() {
  const led = el("span", { class: "led" });
  const index = el("span", { class: "blade-index" });
  const name = el("span");
  const relayChip = el("span", { class: "chip chip-muted", text: "on relay" });
  const meta = el("div", { class: "blade-path" });
  const lineage = el("div", { class: "blade-path mono" });
  const volumes = el("div", { class: "blade-slots" });
  const start = el(
    "button",
    { class: "btn btn-sm", type: "button", dataset: { action: "start" } },
    [icon("play"), el("span", { text: "Start" })],
  );
  const stop = el(
    "button",
    { class: "btn btn-sm", type: "button", dataset: { action: "stop" } },
    [icon("stop"), el("span", { text: "Stop" })],
  );
  const grow = el(
    "button",
    { class: "btn btn-sm", type: "button", dataset: { action: "grow" } },
    [icon("plus"), el("span", { text: "+8G" })],
  );
  const publish = el(
    "button",
    { class: "btn btn-sm", type: "button", dataset: { action: "publish" } },
    [icon("link"), el("span", { text: "Publish" })],
  );
  const remove = el(
    "button",
    {
      class: "icon-btn",
      type: "button",
      dataset: { action: "destroy" },
      attrs: { "aria-label": "Destroy this Space" },
    },
    [icon("close")],
  );

  const row = el("article", { class: "blade" }, [
    el("div", { class: "blade-led" }, [led, index]),
    el("div", { class: "blade-id" }, [
      el("div", { class: "blade-name" }, [name, relayChip]),
      meta,
      lineage,
    ]),
    volumes,
    el("div", { class: "blade-actions" }, [start, stop, grow, publish, remove]),
  ]);

  row.__refs = { led, index, name, relayChip, meta, lineage, volumes, start, stop,
                 grow, publish, remove };
  return row;
}

function paintRow(row, space) {
  const refs = row.__refs;
  const running = space.status === "running";
  refs.led.dataset.on = running ? "true" : "false";
  refs.led.dataset.busy = space.status === "provisioning" ? "true" : "false";
  refs.index.textContent = pad(Number(row.dataset.index || 0));
  refs.name.textContent = space.name;

  const relay = space.relay || null;
  refs.relayChip.hidden = !(space.published && relay && relay.url);
  if (relay && relay.url) refs.relayChip.title = relay.url;

  const endpoint = (space.endpoints || {}).host || "—";
  const template = space.template || null;
  const rootfs = space.rootfs || null;
  const image = (space.image || {}).reference || "?";
  const digest = String((space.image || {}).digest || "").split(":").pop().slice(0, 12);
  const cost = rootfs && Number.isFinite(rootfs.used_gb)
    ? `${rootfs.used_gb} GB thin${rootfs.linked ? " (linked)" : ""}`
    : "usage unknown";
  refs.meta.textContent = `vmid ${space.vmid} · ${space.node} · ${space.status}`
    + ` · ${space.cpus}c/${space.memory_mb} MiB · disk ${space.disk_gb || "?"}G (${cost})`
    + ` · ${endpoint}`;
  // Second line: where this Space comes from.
  const lineage = `image ${image} @${digest}`
    + (template
      ? ` · cloned from template CT ${template.vmid} (${template.lv || "?"}`
        + `${template.size ? ` ${template.size}` : ""})`
      : "");
  refs.lineage.textContent = lineage;

  const mounted = Array.isArray(space.volumes) ? space.volumes : [];
  if (mounted.length) {
    refs.volumes.replaceChildren(
      ...mounted.map((item) =>
        el("span", { class: "attachment" }, [
          icon("link"),
          el("span", { text: item.volume }),
          el("span", { class: "attachment-path", text: item.mount_path }),
        ]),
      ),
    );
  } else {
    refs.volumes.replaceChildren(
      el("span", { class: "chip chip-muted" }, [
        icon("unlink"),
        el("span", { text: "no volume" }),
      ]),
    );
  }

  refs.start.disabled = running;
  refs.stop.disabled = !running;
  refs.grow.disabled = !running;
  refs.publish.hidden = !running;
  refs.publish.replaceChildren(
    icon("link"),
    el("span", { text: space.published ? "Republish" : "Publish" }),
  );
}

export const spacesView = {
  mounted: false,
  endpoints: [
    { name: "spaces", maxAgeMs: 2500 },
    { name: "health", maxAgeMs: 15000 },
  ],

  mount(root) {
    this.root = root;
    this.container = root.querySelector('[data-slot="spaces-rack"]');
    this.list = el("div", { class: "rack-list" });
    this.meta = el("span", { class: "rack-meta" });
    this.container.append(
      el("div", { class: "rack-head" }, [
        el("div", { class: "rack-title" }, [
          icon("layers"),
          el("span", { text: "Cua Spaces" }),
        ]),
        this.meta,
      ]),
      this.list,
    );
    this.list.addEventListener("click", (event) => this.onClick(event));
    this.render();
  },

  update() {
    if (this.root) this.render();
  },

  render() {
    if (!this.list) return;
    const spaces = spaceRows();
    const published = spaces.filter((space) => space.published).length;
    this.meta.textContent = spaces.length
      ? `${num(spaces.length)} spaces · ${num(published)} on the relay`
      : "";

    if (state.spaces === undefined) {
      if (!this.list.querySelector(".empty")) {
        this.list.replaceChildren(
          emptyState({
            iconName: "layers",
            title: "Loading Spaces…",
            text: "Asking mvm for the current Spaces.",
          }),
        );
      }
      return;
    }
    if (!spaces.length) {
      this.list.replaceChildren(
        emptyState({
          iconName: "terminal",
          title: "No Cua Spaces",
          text: "A Space is one LXC created through the mvm Spaces API. "
            + "Create one with `cua sb create <image> --runtime proxmox`, "
            + "or `sudo mvm space create <name>`.",
        }),
      );
      return;
    }
    if (this.list.querySelector(".empty")) this.list.replaceChildren();
    const rows = reconcile(this.list, spaces, {
      key: (space) => space.name,
      create: () => buildRow(),
      update: (row, space) => paintRow(row, space),
    });
    rows.forEach((row, index) => {
      row.dataset.index = String(index);
      row.__refs.index.textContent = pad(index);
    });
  },

  async onClick(event) {
    const button = event.target.closest("[data-action]");
    if (!button) return;
    const row = button.closest("[data-key]");
    if (!row) return;
    const name = row.dataset.key;
    const action = button.dataset.action;
    button.disabled = true;
    try {
      if (action === "start" || action === "stop") {
        await api.post(`spaces/${encodeURIComponent(name)}/${action}`, {}, { timeout: 300000 });
        toast(`${action === "start" ? "Started" : "Stopped"} ${name}`, { tone: "ok" });
        refreshNow();
        return;
      }
      if (action === "grow") {
        await api.post(`spaces/${encodeURIComponent(name)}/resize`, { grow_gb: 8 }, { timeout: 300000 });
        toast(`Grew ${name}`, { tone: "ok", detail: "rootfs extended online" });
        refreshNow();
        return;
      }
      if (action === "publish") {
        const payload = await api.post(`spaces/${encodeURIComponent(name)}/publish`, {}, { timeout: 300000 });
        toast(`Published ${name}`, {
          tone: "ok",
          detail: payload && payload.url ? payload.url : "on the Cua relay",
        });
        refreshNow();
        return;
      }
      if (action === "destroy") {
        const confirmed = await confirmDialog({
          title: `Destroy ${name}?`,
          description: "The container is deleted. Its volumes are kept (they are host directories).",
          confirmLabel: "Destroy",
        });
        if (!confirmed) return;
        await api.del(`spaces/${encodeURIComponent(name)}?force=true`, { timeout: 300000 });
        toast(`Destroyed ${name}`, { tone: "ok" });
        refreshNow();
      }
    } catch (error) {
      toast(`Could not ${action} ${name}`, { tone: "error", detail: error.message });
    } finally {
      button.disabled = false;
    }
  },
};

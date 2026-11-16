/*
 * Guests: every container and VM on the cluster, not just the ones mvm owns.
 *
 * mvm only manages what it created: `/v1/instances` is the ownership ledger and
 * `/v1/spaces` holds the Cua Spaces. This view is the actual inventory, so
 * hand-made containers, Space template containers and anything else are
 * visible instead of silently missing.
 *
 * Each row says what kind of thing it is:
 *   instance        owned by mvm (`mvm create`)
 *   space           a Cua Space (shown on the Spaces view)
 *   space-template  the image template containers Spaces are cloned from
 *   unmanaged       present on the node but unknown to mvm (read-only here)
 */

import { state } from "../store.js";
import { el, icon, emptyState, toast } from "../ui.js";
import { num } from "../format.js";

function guestRows() {
  const payload = state.guests;
  const rows = payload && Array.isArray(payload.guests) ? payload.guests : [];
  return rows.slice().sort((a, b) => Number(a.vmid) - Number(b.vmid));
}

function classify(guest, spaces, instances) {
  // The API classifies guests itself (`kind`); fall back to the local view of
  // the world when talking to an older mvm.
  if (guest.kind) return guest.kind;
  if (guest.template) return "space-template";
  const vmid = Number(guest.vmid);
  if (spaces.some((space) => Number(space.vmid) === vmid)) return "space";
  if (instances.some((instance) => Number(instance.vmid) === vmid)) return "instance";
  if (guest.managed) return "instance";
  return "unmanaged";
}

const LABEL = {
  instance: "mvm instance",
  space: "Cua Space",
  "space-template": "Space template",
  template: "Proxmox template",
  unmanaged: "unmanaged",
};

function pad(index) {
  return String(index + 1).padStart(2, "0");
}

function buildRow() {
  const led = el("span", { class: "led" });
  const index = el("span", { class: "blade-index" });
  const name = el("span");
  const kind = el("span", { class: "chip chip-muted" });
  const meta = el("div", { class: "blade-path" });
  const linkWrap = el("div", { class: "blade-actions" });
  const row = el("article", { class: "blade" }, [
    el("div", { class: "blade-led" }, [led, index]),
    el("div", { class: "blade-id" }, [
      el("div", { class: "blade-name" }, [name, kind]),
      meta,
    ]),
    el("div", { class: "blade-slots" }),
    linkWrap,
  ]);
  row.__refs = { led, index, name, kind, meta, linkWrap };
  return row;
}

function paintRow(row, guest, classification) {
  const refs = row.__refs;
  refs.led.dataset.on = guest.status === "running" ? "true" : "false";
  refs.led.dataset.busy = guest.lock ? "true" : "false";
  refs.index.textContent = pad(Number(row.dataset.index || 0));
  refs.name.textContent = guest.name || `CT${guest.vmid}`;
  refs.kind.textContent = LABEL[classification] || classification;
  refs.kind.dataset.kind = classification;
  // Which image a template container represents, and which template a Space
  // was cloned from: that lineage is the reason the row exists at all.
  const images = state.images && Array.isArray(state.images.images) ? state.images.images : [];
  const spaces = state.spaces && Array.isArray(state.spaces.spaces) ? state.spaces.spaces : [];
  const image = images.find((item) => Number(item.template_vmid) === Number(guest.vmid));
  const space = spaces.find((item) => Number(item.vmid) === Number(guest.vmid));
  refs.meta.textContent = `vmid ${guest.vmid} · ${guest.node} · ${guest.type}`
    + ` · ${guest.status}`
    + (guest.lock ? ` · lock ${guest.lock}` : "")
    + (guest.template ? " · template" : "")
    + (image ? ` · image ${image.reference} @${image.short_digest}` : "")
    + (space && space.template
      ? ` · cloned from CT ${space.template.vmid}`
      : "");

  const actions = [];
  if (classification === "space" || classification === "instance") {
    actions.push(
      el("a", {
        class: "btn btn-sm",
        href: classification === "space" ? "#/spaces" : "#/instances",
        text: "Open",
      }),
    );
  }
  if (classification === "unmanaged") {
    actions.push(
      el("span", {
        class: "chip chip-muted",
        text: "not mvm-managed",
        title: "mvm never destroys or configures containers it did not create",
      }),
    );
  }
  refs.linkWrap.replaceChildren(...actions);
}

export const guestsView = {
  mounted: false,
  endpoints: [
    { name: "guests", maxAgeMs: 15000 },
    { name: "images", maxAgeMs: 15000 },
    { name: "spaces", maxAgeMs: 5000 },
    { name: "instances", maxAgeMs: 5000 },
    { name: "health", maxAgeMs: 15000 },
  ],

  mount(root) {
    this.root = root;
    this.container = root.querySelector('[data-slot="guests-rack"]');
    this.list = el("div", { class: "rack-list" });
    this.meta = el("span", { class: "rack-meta" });
    this.container.append(
      el("div", { class: "rack-head" }, [
        el("div", { class: "rack-title" }, [
          icon("node"),
          el("span", { text: "All guests on the cluster" }),
        ]),
        this.meta,
      ]),
      this.list,
    );
    this.render();
  },

  update() {
    if (this.root) this.render();
  },

  render() {
    if (!this.list) return;
    const guests = guestRows();
    const spaces = state.spaces && Array.isArray(state.spaces.spaces) ? state.spaces.spaces : [];
    const instances = state.instances && Array.isArray(state.instances.instances)
      ? state.instances.instances
      : [];
    const counts = guests.reduce((acc, guest) => {
      const kind = classify(guest, spaces, instances);
      acc[kind] = (acc[kind] || 0) + 1;
      return acc;
    }, {});
    this.meta.textContent = guests.length
      ? `${num(guests.length)} guests · ${num(counts.space || 0)} spaces`
        + ` · ${num(counts.instance || 0)} instances`
        + ` · ${num((counts["space-template"] || 0) + (counts.template || 0))} templates`
        + ` · ${num(counts.unmanaged || 0)} unmanaged`
      : "";

    if (state.guests === undefined) {
      if (!this.list.querySelector(".empty")) {
        this.list.replaceChildren(
          emptyState({
            iconName: "node",
            title: "Loading guests…",
            text: "Asking Proxmox for the cluster inventory.",
          }),
        );
      }
      return;
    }
    if (!guests.length) {
      this.list.replaceChildren(
        emptyState({
          iconName: "node",
          title: "No guests",
          text: "The cluster reports no containers or VMs.",
        }),
      );
      return;
    }
    if (this.list.querySelector(".empty")) this.list.replaceChildren();

    const rows = guests.map((guest) => {
      const kind = classify(guest, spaces, instances);
      let row = this.list.querySelector(`[data-key="guest-${guest.vmid}"]`);
      if (!row) {
        row = buildRow();
        row.dataset.key = `guest-${guest.vmid}`;
        this.list.append(row);
      }
      paintRow(row, guest, kind);
      return row;
    });
    rows.forEach((row, index) => {
      row.dataset.index = String(index);
      row.__refs.index.textContent = pad(index);
    });
  },
};

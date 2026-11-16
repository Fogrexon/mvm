/*
 * Images: the Space templates.
 *
 * An "image" is not a file mvm keeps lying around — it is a **template
 * container**: a stopped container definition (config) plus one rootfs volume
 * that every Space is linked-cloned from. That is why an image row carries both
 * the OCI digest it came from and the Proxmox template container that now
 * represents it, with the thin-pool cost of that volume and the Spaces it backs.
 */

import { state } from "../store.js";
import { el, icon, reconcile, emptyState } from "../ui.js";
import { num, bytes, relTime } from "../format.js";

function imageRows() {
  const payload = state.images;
  const rows = payload && Array.isArray(payload.images) ? payload.images : [];
  return rows.slice().sort((a, b) => Number(a.template_vmid) - Number(b.template_vmid));
}

function pad(index) {
  return String(index + 1).padStart(2, "0");
}

function buildRow() {
  const led = el("span", { class: "led" });
  const index = el("span", { class: "blade-index" });
  const name = el("span");
  const present = el("span", { class: "chip chip-muted" });
  const meta = el("div", { class: "blade-path" });
  const slots = el("div", { class: "blade-slots" });
  const row = el("article", { class: "blade" }, [
    el("div", { class: "blade-led" }, [led, index]),
    el("div", { class: "blade-id" }, [
      el("div", { class: "blade-name" }, [name, present]),
      meta,
    ]),
    slots,
  ]);
  row.__refs = { led, index, name, present, meta, slots };
  return row;
}

function paintRow(row, image) {
  const refs = row.__refs;
  const rootfs = image.rootfs || {};
  const spaces = Array.isArray(image.spaces) ? image.spaces : [];
  refs.led.dataset.on = image.template_present ? "true" : "false";
  refs.index.textContent = pad(Number(row.dataset.index || 0));
  refs.name.textContent = image.reference || "(unnamed image)";

  refs.present.textContent = rootfs.template ? "template" : "container";
  refs.present.hidden = false;

  const used = Number.isFinite(image.used_gb) ? `${image.used_gb} GB used` : "usage unknown";
  refs.meta.textContent = `digest ${image.short_digest || "?"}`
    + ` · template CT ${image.template_vmid}`
    + ` · ${rootfs.volid || "rootfs ?"}`
    + ` · ${rootfs.size || "?"} thin · ${used}`
    + ` · ${relTime(image.created_at)}`;

  const chips = [];
  if (spaces.length) {
    chips.push(
      el("span", { class: "attachment" }, [
        icon("layers"),
        el("span", { text: `${num(spaces.length)} space${spaces.length === 1 ? "" : "s"}` }),
        el("span", { class: "attachment-path", text: spaces.join(", ") }),
      ]),
    );
  } else {
    chips.push(
      el("span", { class: "chip chip-muted" }, [
        icon("unlink"),
        el("span", { text: "no Space uses it yet" }),
      ]),
    );
  }
  if (!image.template_present) {
    chips.push(
      el("span", { class: "chip chip-muted", text: "template container missing" }),
    );
  }
  refs.slots.replaceChildren(...chips);
}

export const imagesView = {
  mounted: false,
  endpoints: [
    { name: "images", maxAgeMs: 15000 },
    { name: "spaces", maxAgeMs: 5000 },
    { name: "health", maxAgeMs: 15000 },
  ],

  mount(root) {
    this.root = root;
    this.container = root.querySelector('[data-slot="images-rack"]');
    this.list = el("div", { class: "rack-list" });
    this.meta = el("span", { class: "rack-meta" });
    this.container.append(
      el("div", { class: "rack-head" }, [
        el("div", { class: "rack-title" }, [
          icon("disk"),
          el("span", { text: "Space images (template containers)" }),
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
    const images = imageRows();
    const spaces = state.spaces && Array.isArray(state.spaces.spaces) ? state.spaces.spaces : [];
    this.meta.textContent = images.length
      ? `${num(images.length)} images · ${num(spaces.length)} spaces`
      : "";

    if (state.images === undefined) {
      if (!this.list.querySelector(".empty")) {
        this.list.replaceChildren(
          emptyState({
            iconName: "disk",
            title: "Loading images…",
            text: "Asking mvm for the converted images.",
          }),
        );
      }
      return;
    }
    if (!images.length) {
      this.list.replaceChildren(
        emptyState({
          iconName: "disk",
          title: "No images yet",
          text: "mvm converts an OCI image into a template container the first time a Space uses it "
            + "(`sudo mvm space image-build <image>`, or just create a Space).",
        }),
      );
      return;
    }
    if (this.list.querySelector(".empty")) this.list.replaceChildren();
    const rows = reconcile(this.list, images, {
      key: (image) => image.digest,
      create: () => buildRow(),
      update: (row, image) => paintRow(row, image),
    });
    rows.forEach((row, index) => {
      row.dataset.index = String(index);
      row.__refs.index.textContent = pad(index);
    });
  },
};

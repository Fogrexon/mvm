/*
 * Volumes: the "rack" view. Each blade is a persistent host directory, its
 * attachments (possibly several for shared volumes), and lazily loaded disk
 * usage. Attach / detach / adopt / create all run through the API proxy.
 */

import { state, refreshNow } from "../store.js";
import {
  el,
  icon,
  reconcile,
  emptyState,
  openFormModal,
  confirmDialog,
  toast,
  fieldValue,
} from "../ui.js";
import { bytes, num, relTime } from "../format.js";
import * as api from "../api.js";

const MOUNT_DEFAULT = "/workspace";

function volumeRows() {
  const payload = state.volumes;
  return payload && Array.isArray(payload.volumes) ? payload.volumes : [];
}

function instanceRows() {
  const payload = state.instances;
  return payload && Array.isArray(payload.instances) ? payload.instances : [];
}

function pad(index) {
  return String(index + 1).padStart(2, "0");
}

function field(label, control, hint = null) {
  return el("label", { class: "field" }, [
    el("span", { class: "field-label" }, [el("span", { text: label })]),
    control,
    hint ? el("span", { class: "field-hint", text: hint }) : null,
  ]);
}

function switchField({ name, title, hint, checked = false }) {
  return el("label", { class: "switch" }, [
    el("input", { type: "checkbox", name, checked }),
    el("span", { class: "switch-track" }),
    el("span", { class: "switch-text" }, [
      el("b", { text: title }),
      el("span", { text: hint }),
    ]),
  ]);
}

/* -- blade ---------------------------------------------------------------- */
function buildBlade() {
  const led = el("span", { class: "led" });
  const index = el("span", { class: "blade-index" });
  const name = el("span");
  const shared = el("span", { class: "chip chip-muted", text: "shared" });
  const path = el("div", { class: "blade-path" });
  const slots = el("div", { class: "blade-slots" });
  const attach = el(
    "button",
    { class: "btn btn-sm", type: "button", dataset: { action: "attach" } },
    [icon("link"), el("span", { text: "Attach" })],
  );
  const details = el(
    "button",
    {
      class: "icon-btn",
      type: "button",
      dataset: { action: "details" },
      attrs: { "aria-label": "Show volume details", "aria-expanded": "false" },
    },
    [icon("chevron")],
  );
  const detail = el("div", { class: "blade-detail" });

  const blade = el("article", { class: "blade" }, [
    el("div", { class: "blade-led" }, [led, index]),
    el("div", { class: "blade-id" }, [
      el("div", { class: "blade-name" }, [name, shared]),
      path,
    ]),
    slots,
    el("div", { class: "blade-actions" }, [attach, details]),
    detail,
  ]);

  blade.__refs = { led, index, name, shared, path, slots, attach, details, detail };
  return blade;
}

function paintBlade(blade, volume) {
  const refs = blade.__refs;
  refs.led.dataset.on = volume.exists ? "true" : "false";
  refs.led.dataset.busy = volume.exists ? "false" : "true";
  refs.index.textContent = pad(Number(blade.dataset.index || 0));
  refs.name.textContent = volume.name;
  refs.shared.hidden = !volume.shared;
  refs.path.textContent = volume.path || "";

  const attachments = Array.isArray(volume.attachments) ? volume.attachments : [];
  if (attachments.length) {
    refs.slots.replaceChildren(
      ...attachments.map((attachment) =>
        el("span", { class: "attachment" }, [
          icon("link"),
          el("span", { text: attachment.instance }),
          el("span", { class: "attachment-path", text: attachment.mount_path }),
          el(
            "button",
            {
              class: "attachment-x",
              type: "button",
              dataset: { action: "detach", instance: attachment.instance },
              attrs: { "aria-label": `Detach ${volume.name} from ${attachment.instance}` },
            },
            [icon("close")],
          ),
        ]),
      ),
    );
  } else {
    refs.slots.replaceChildren(
      el("span", { class: "chip chip-muted" }, [
        icon("unlink"),
        el("span", { text: "unattached" }),
      ]),
    );
  }
}

function renderDetail(detail, volume, extra) {
  const groups = [];
  const group = (label, value, mono = false) =>
    groups.push(
      el("div", { class: "detail-group" }, [
        el("span", { class: "detail-label", text: label }),
        el("span", { class: mono ? "detail-value mono" : "detail-value", text: value }),
      ]),
    );

  group("Host path", volume.path || "—", true);
  group("Node", volume.node || "—");
  group("Size hint", volume.size_hint || "not recorded");
  group("Created", volume.created_at ? relTime(volume.created_at) : "—");
  if (extra) {
    if (Number.isFinite(extra.disk_usage_bytes)) {
      group("On disk", bytes(extra.disk_usage_bytes));
    }
    const fs = extra.filesystem;
    if (fs && Number.isFinite(fs.total_bytes)) {
      group("Filesystem", `${bytes(fs.used_bytes)} used · ${bytes(fs.free_bytes)} free of ${bytes(fs.total_bytes)}`);
    } else {
      group("Filesystem", "directory missing");
    }
    const mounts = Array.isArray(extra.mounts) ? extra.mounts : [];
    group(
      "Attachments",
      mounts.length
        ? mounts.map((mount) => `${mount.instance} → ${mount.mount_path}`).join(", ")
        : "none",
    );
  }
  detail.replaceChildren(...groups);
}

/* -- view ---------------------------------------------------------------- */
export const volumesView = {
  mounted: false,
  endpoints: [
    { name: "volumes", maxAgeMs: 5000 },
    { name: "instances", maxAgeMs: 5000 },
    { name: "health", maxAgeMs: 15000 },
  ],

  mount(root) {
    this.root = root;
    this.container = root.querySelector('[data-slot="rack"]');
    this.list = el("div", { class: "rack-list" });
    this.meta = el("span", { class: "rack-meta" });
    this.container.append(
      el("div", { class: "rack-head" }, [
        el("div", { class: "rack-title" }, [icon("layers"), el("span", { text: "Volume rack" })]),
        this.meta,
      ]),
      this.list,
    );

    const adopt = root.querySelector('[data-action="adopt-volume"]');
    if (adopt) adopt.addEventListener("click", () => this.openAdopt());
    const create = root.querySelector('[data-action="new-volume"]');
    if (create) create.addEventListener("click", () => this.openCreate());

    this.list.addEventListener("click", (event) => this.onClick(event));
    this.render();
  },

  update() {
    if (this.root) this.render();
  },

  render() {
    if (!this.list) return;
    const volumes = volumeRows();
    const attachments = volumes.reduce(
      (total, volume) => total + (Array.isArray(volume.attachments) ? volume.attachments.length : 0),
      0,
    );
    this.meta.textContent = volumes.length
      ? `${num(volumes.length)} volumes · ${num(attachments)} attachments`
      : "";

    if (!volumes.length) {
      if (!this.list.querySelector(".empty")) {
        this.list.replaceChildren(
          emptyState({
            iconName: "disk",
            title: "No volumes yet",
            text: "Volumes are host directories that survive container destruction. Create one, or adopt an existing directory.",
            action: el("div", { class: "row" }, [
              el(
                "button",
                {
                  class: "btn btn-primary",
                  type: "button",
                  dataset: { action: "adopt-volume" },
                },
                [icon("link"), el("span", { text: "Adopt a directory" })],
              ),
            ]),
          }),
        );
        const adopt = this.list.querySelector('[data-action="adopt-volume"]');
        if (adopt) adopt.addEventListener("click", () => this.openAdopt());
      }
      return;
    }

    if (this.list.querySelector(".empty")) this.list.replaceChildren();
    const blades = reconcile(this.list, volumes, {
      key: (volume) => volume.name,
      create: () => buildBlade(),
      update: (blade, volume) => paintBlade(blade, volume),
    });
    blades.forEach((blade, index) => {
      blade.dataset.index = String(index);
      blade.__refs.index.textContent = pad(index);
    });
  },

  onClick(event) {
    const button = event.target.closest("[data-action]");
    if (!button) return;
    const blade = button.closest("[data-key]");
    if (!blade) return;
    const name = blade.dataset.key;

    if (button.dataset.action === "attach") {
      this.openAttach(name, blade);
      return;
    }
    if (button.dataset.action === "detach") {
      this.confirmDetach(name, button.dataset.instance || "");
      return;
    }
    if (button.dataset.action === "details") {
      this.toggleDetails(name, blade, button);
    }
  },

  toggleDetails(name, blade, button) {
    const open = !blade.classList.contains("is-open");
    blade.classList.toggle("is-open", open);
    button.setAttribute("aria-expanded", open ? "true" : "false");
    if (!open) return;
    const refs = blade.__refs;
    const cached = blade.__detail;
    if (cached && Date.now() - (blade.__detailAt || 0) < 15000) {
      renderDetail(refs.detail, cached.volume, cached.extra);
      return;
    }
    refs.detail.replaceChildren(el("span", { class: "detail-value", text: "loading details…" }));
    api
      .get(`volumes/${encodeURIComponent(name)}`, { timeout: 60000 })
      .then((payload) => {
        blade.__detail = { volume: payload, extra: payload };
        blade.__detailAt = Date.now();
        if (blade.classList.contains("is-open")) renderDetail(refs.detail, payload, payload);
      })
      .catch((error) => {
        refs.detail.replaceChildren(
          el("span", { class: "field-error", text: `Could not load details: ${error.message}` }),
        );
      });
  },

  async openAttach(name, blade) {
    const volume = volumeRows().find((row) => row.name === name);
    let instances = instanceRows();
    if (!instances.length) {
      try {
        const payload = await api.get("instances", { timeout: 60000 });
        instances = Array.isArray(payload.instances) ? payload.instances : [];
      } catch (error) {
        toast("Could not load instances", { tone: "error", detail: error.message });
        return;
      }
    }
    if (!instances.length) {
      toast("Nothing to attach to", {
        tone: "warn",
        detail: "Create an instance first, then attach this volume.",
      });
      return;
    }

    const attachedTo = new Set(
      (volume && Array.isArray(volume.attachments) ? volume.attachments : []).map((a) => a.instance),
    );
    const select = el(
      "select",
      { class: "select", name: "instance" },
      instances.map((instance) =>
        el("option", {
          value: instance.name,
          text: `${instance.name} · vmid ${instance.vmid} · ${instance.state}${attachedTo.has(instance.name) ? " (attached)" : ""}`,
        }),
      ),
    );
    const mountPath = el("input", {
      class: "input",
      name: "mount_path",
      value: MOUNT_DEFAULT,
      attrs: { placeholder: MOUNT_DEFAULT, spellcheck: "false", autocomplete: "off" },
    });
    const note =
      volume && volume.shared === false
        ? "This volume backend is not configured as shared: a second attachment may be refused by the API."
        : null;

    openFormModal({
      title: `Attach ${name}`,
      subtitle: volume ? volume.path : null,
      note,
      fields: [
        field("Instance", select),
        field("Mount path inside the container", mountPath, "Absolute path, e.g. /workspace"),
        switchField({
          name: "shared",
          title: "Shared mount",
          hint: "Allow the same volume on more than one container",
          checked: Boolean(volume && volume.shared),
        }),
      ],
      submitLabel: "Attach volume",
      async onSubmit(form) {
        const instance = fieldValue(form, "instance");
        const path = fieldValue(form, "mount_path") || MOUNT_DEFAULT;
        if (!instance) throw new Error("Pick an instance");
        if (!path.startsWith("/")) throw new Error("Mount path must be absolute, e.g. /workspace");
        if (path.includes(":")) throw new Error("Mount path must not contain ':'");
        await api.post(
          `volumes/${encodeURIComponent(name)}/attach`,
          { instance, mount_path: path, shared: form.elements.namedItem("shared").checked },
          { timeout: 180000 },
        );
        toast(`Attached ${name}`, { tone: "ok", detail: `${instance} → ${path}` });
        refreshNow();
      },
    });
  },

  async confirmDetach(name, instance) {
    if (!instance) return;
    const confirmed = await confirmDialog({
      title: `Detach ${name}?`,
      description: `The volume will be unmounted from ${instance}. The directory and its data are kept.`,
      confirmLabel: "Detach",
    });
    if (!confirmed) return;
    try {
      await api.post(
        `volumes/${encodeURIComponent(name)}/detach`,
        { instance },
        { timeout: 180000 },
      );
      toast(`Detached ${name}`, { tone: "ok", detail: `from ${instance}` });
      refreshNow();
    } catch (error) {
      toast(`Could not detach ${name}`, { tone: "error", detail: error.message });
    }
  },

  openAdopt() {
    const source = el("input", {
      class: "input",
      name: "source",
      attrs: { placeholder: "/mnt/pool/existing-dir", spellcheck: "false", autocomplete: "off" },
    });
    const name = el("input", {
      class: "input",
      name: "name",
      attrs: { placeholder: "optional (derived from the path)", spellcheck: "false", autocomplete: "off" },
    });
    const sizeHint = el("input", {
      class: "input",
      name: "size_hint",
      attrs: { placeholder: "optional, e.g. 500G", spellcheck: "false", autocomplete: "off" },
    });

    openFormModal({
      title: "Adopt a directory",
      subtitle: "Register an existing host directory as an mvm volume without moving its data.",
      fields: [
        field("Source directory", source, "Absolute path on the Proxmox node"),
        field("Volume name", name),
        field("Size hint", sizeHint, "Free-form, shown in the panel only"),
      ],
      submitLabel: "Adopt",
      async onSubmit(form) {
        const sourcePath = fieldValue(form, "source");
        if (!sourcePath.startsWith("/")) throw new Error("Source must be an absolute path");
        const payload = await api.post(
          "volumes/adopt",
          {
            source: sourcePath,
            name: fieldValue(form, "name") || undefined,
            size_hint: fieldValue(form, "size_hint") || undefined,
          },
          { timeout: 120000 },
        );
        toast("Directory adopted", {
          tone: "ok",
          detail: payload && payload.name ? `volume ${payload.name}` : sourcePath,
        });
        refreshNow();
      },
    });
  },

  openCreate() {
    const name = el("input", {
      class: "input",
      name: "name",
      attrs: { placeholder: "e.g. datasets", spellcheck: "false", autocomplete: "off" },
    });
    const sizeHint = el("input", {
      class: "input",
      name: "size_hint",
      attrs: { placeholder: "optional, e.g. 100G", spellcheck: "false", autocomplete: "off" },
    });

    openFormModal({
      title: "New volume",
      subtitle: "Creates a host directory that containers can mount and that survives their destruction.",
      fields: [
        field("Name", name, "lowercase letters, digits and dashes"),
        field("Size hint", sizeHint),
      ],
      submitLabel: "Create volume",
      async onSubmit(form) {
        const volumeName = fieldValue(form, "name");
        if (!/^[a-z0-9][a-z0-9-]{0,37}$/.test(volumeName)) {
          throw new Error("Name must be lowercase letters, digits and dashes (max 38 chars)");
        }
        const payload = await api.post(
          "volumes",
          { name: volumeName, size_hint: fieldValue(form, "size_hint") || undefined },
          { timeout: 120000 },
        );
        toast("Volume created", {
          tone: "ok",
          detail: payload && payload.path ? payload.path : volumeName,
        });
        refreshNow();
      },
    });
  },
};

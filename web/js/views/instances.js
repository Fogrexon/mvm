/*
 * Instances: one card per mvm-owned container with live state, per-card power
 * actions, destroy confirmation and a revealable `mvm enter` command.
 */

import { state, refreshNow } from "../store.js";
import { el, icon, reconcile, emptyState, confirmDialog, toast, withBusy, copyText } from "../ui.js";
import { num, relTime } from "../format.js";
import * as api from "../api.js";

function instanceRows() {
  const payload = state.instances;
  return payload && Array.isArray(payload.instances) ? payload.instances : [];
}

function profileFor(name) {
  const payload = state.profiles;
  const profiles = payload && Array.isArray(payload.profiles) ? payload.profiles : [];
  return profiles.find((profile) => profile.name === name) || null;
}

function volumesFor(instanceName) {
  const payload = state.volumes;
  const volumes = payload && Array.isArray(payload.volumes) ? payload.volumes : [];
  return volumes
    .map((volume) => ({ volume, attachment: (volume.attachments || []).find((a) => a.instance === instanceName) }))
    .filter((entry) => Boolean(entry.attachment));
}

/* -- card ---------------------------------------------------------------- */
function buildCard() {
  const name = el("h2", { class: "instance-name" });
  const vmid = el("span", { class: "instance-vmid" });
  const pill = el("span", { class: "state-pill" });
  const meta = el("div", { class: "instance-meta" });

  const specNodes = {};
  const specs = el("div", { class: "instance-specs" });
  for (const [key, label] of [
    ["cores", "Cores"],
    ["memory", "Memory"],
    ["disk", "Disk"],
  ]) {
    const value = el("span", { class: "mini-value" });
    specNodes[key] = value;
    specs.append(
      el("div", { class: "mini-stat" }, [
        el("span", { class: "mini-label", text: label }),
        value,
      ]),
    );
  }

  const vols = el("div", { class: "instance-vols" });

  const start = actionButton("start", "play", "Start", "btn");
  const stop = actionButton("stop", "stop", "Stop", "btn");
  const restart = actionButton("restart", "restart", "Restart", "btn");
  const destroy = actionButton("destroy", "trash", null, "btn btn-danger btn-sm", "Destroy instance");
  const shell = actionButton("shell", "terminal", null, "icon-btn", "Show shell command");

  const actions = el("div", { class: "instance-actions" }, [
    start,
    stop,
    restart,
    destroy,
    el("span", { class: "spacer" }),
    shell,
  ]);

  const shellCode = el("code", {});
  const shellRow = el("div", { class: "shell-row", hidden: true }, [
    el("div", { class: "code-row" }, [
      shellCode,
      el(
        "button",
        {
          class: "icon-btn",
          type: "button",
          dataset: { action: "copy-shell" },
          attrs: { "aria-label": "Copy shell command" },
        },
        [icon("copy")],
      ),
    ]),
  ]);

  const card = el("article", { class: "instance-card glass" }, [
    el("header", { class: "instance-head" }, [
      el("div", { class: "instance-id" }, [name, vmid]),
      pill,
    ]),
    meta,
    specs,
    vols,
    actions,
    shellRow,
  ]);

  card.__refs = { name, vmid, pill, meta, specs: specNodes, vols, start, stop, restart, destroy, shell, shellRow, shellCode };
  return card;
}

function actionButton(action, iconName, label, className, ariaLabel = null) {
  return el(
    "button",
    {
      class: className,
      type: "button",
      dataset: { action },
      attrs: { "aria-label": ariaLabel || label || action },
      title: ariaLabel || label || action,
    },
    [icon(iconName), label ? el("span", { text: label }) : null],
  );
}

function paintCard(card, instance) {
  const refs = card.__refs;
  const running = instance.state === "running";
  const missing = instance.state === "missing";

  refs.name.textContent = instance.name;
  refs.vmid.textContent = `vmid ${instance.vmid} · ${instance.node || "unknown node"}`;
  refs.pill.dataset.state = running ? "running" : missing ? "missing" : "stopped";
  refs.pill.textContent = instance.state || "unknown";
  card.dataset.state = running ? "running" : "stopped";

  // Meta chips: profile, GPU, created.
  const chips = [
    el("span", { class: "chip" }, [icon("cpu"), el("span", { text: instance.profile || "profile" })]),
  ];
  if (instance.gpu_id) {
    chips.push(
      el("span", { class: "chip chip-gpu", title: instance.gpu_mode || "exclusive" }, [
        icon("gpu"),
        el("span", { text: instance.gpu_id }),
      ]),
    );
  }
  if (instance.created_at) {
    chips.push(el("span", { class: "chip chip-muted", text: `created ${relTime(instance.created_at)}` }));
  }
  refs.meta.replaceChildren(...chips);

  const profile = profileFor(instance.profile);
  refs.specs.cores.textContent = profile ? `${profile.cores}` : "—";
  refs.specs.memory.textContent = profile ? `${num(profile.memory_gb)} GB` : "—";
  refs.specs.disk.textContent = profile ? `${num(profile.disk_gb)} GB` : "—";

  const volumes = volumesFor(instance.name);
  if (volumes.length) {
    refs.vols.replaceChildren(
      ...volumes.map(({ volume, attachment }) =>
        el("span", { class: "chip", title: `${volume.path} → ${attachment.mount_path}` }, [
          icon("disk"),
          el("span", { text: volume.name }),
          el("span", { class: "dim mono", text: attachment.mount_path }),
        ]),
      ),
    );
    refs.vols.hidden = false;
  } else {
    refs.vols.replaceChildren();
    refs.vols.hidden = true;
  }

  refs.start.hidden = running;
  refs.stop.hidden = !running;
  refs.restart.hidden = !running;
  refs.destroy.disabled = missing;

  refs.shellCode.textContent = `mvm enter ${instance.name}`;
}

/* -- actions ------------------------------------------------------------- */
function describeResult(action, payload) {
  if (!payload) return null;
  if (action === "start" || action === "stop" || action === "restart") {
    const stateText = payload.state || payload.status;
    return stateText ? `state: ${stateText}` : null;
  }
  if (action === "destroy") {
    return payload.container_present === false ? "container removed" : null;
  }
  if (payload.vmid) return `vmid ${payload.vmid}`;
  return null;
}

async function runPowerAction(name, action, button) {
  await withBusy(button, async () => {
    try {
      const payload = await api.post(`instances/${encodeURIComponent(name)}/${action}`, {}, { timeout: 180000 });
      toast(`${action} ${name}`, { tone: "ok", detail: describeResult(action, payload) });
      refreshNow();
    } catch (error) {
      toast(`Could not ${action} ${name}`, { tone: "error", detail: error.message });
    }
  });
}

async function destroyInstance(name, button) {
  const confirmed = await confirmDialog({
    title: `Destroy ${name}?`,
    description: "The container and its mvm record are removed. Attached volumes survive.",
    note: "This cannot be undone.",
    confirmLabel: "Destroy",
    danger: true,
    requireText: name,
  });
  if (!confirmed) return;
  await withBusy(button, async () => {
    try {
      const payload = await api.del(`instances/${encodeURIComponent(name)}`, { timeout: 240000 });
      toast(`Destroyed ${name}`, { tone: "ok", detail: describeResult("destroy", payload) });
      refreshNow();
    } catch (error) {
      toast(`Could not destroy ${name}`, { tone: "error", detail: error.message });
    }
  });
}

/* -- view ---------------------------------------------------------------- */
export const instancesView = {
  mounted: false,
  query: "",
  stateFilter: "all",
  endpoints: [
    { name: "instances", every: 1 },
    { name: "volumes", every: 2 },
    { name: "profiles", every: 10 },
    { name: "gpus", every: 4 },
    { name: "health", every: 4 },
  ],

  mount(root) {
    this.root = root;
    this.container = root.querySelector('[data-slot="instances"]');
    this.count = root.querySelector('[data-slot="instance-count"]');

    const search = root.querySelector("#instance-search");
    search.addEventListener("input", () => {
      this.query = search.value.trim().toLowerCase();
      this.render();
    });

    const filter = root.querySelector("#instance-filter");
    filter.addEventListener("click", (event) => {
      const button = event.target.closest(".seg");
      if (!button) return;
      this.stateFilter = button.dataset.state || "all";
      for (const segment of filter.querySelectorAll(".seg")) {
        const active = segment === button;
        segment.classList.toggle("is-active", active);
        segment.setAttribute("aria-pressed", active ? "true" : "false");
      }
      this.render();
    });

    this.container.addEventListener("click", (event) => this.onClick(event));
    this.render();
  },

  onClick(event) {
    const button = event.target.closest("[data-action]");
    if (!button) return;
    const card = button.closest("[data-key]");
    if (!card) return;
    const name = card.dataset.key;
    const action = button.dataset.action;
    const refs = card.__refs;

    if (action === "start" || action === "stop" || action === "restart") {
      runPowerAction(name, action, button);
      return;
    }
    if (action === "destroy") {
      destroyInstance(name, button);
      return;
    }
    if (action === "shell") {
      refs.shellRow.hidden = !refs.shellRow.hidden;
      button.setAttribute("aria-expanded", refs.shellRow.hidden ? "false" : "true");
      return;
    }
    if (action === "copy-shell") {
      copyText(`mvm enter ${name}`).then((ok) => {
        toast(ok ? "Copied shell command" : "Copy failed", {
          tone: ok ? "ok" : "warn",
          detail: `mvm enter ${name}`,
        });
      });
    }
  },

  matches(instance) {
    if (this.stateFilter !== "all" && instance.state !== this.stateFilter) return false;
    if (!this.query) return true;
    const haystack = [instance.name, instance.profile, instance.node, instance.vmid]
      .filter(Boolean)
      .join(" ")
      .toLowerCase();
    return haystack.includes(this.query);
  },

  update() {
    if (this.root) this.render();
  },

  render() {
    if (!this.container) return;
    const rows = instanceRows()
      .slice()
      .sort((a, b) => String(a.name).localeCompare(String(b.name)));
    const visible = rows.filter((row) => this.matches(row));
    const running = rows.filter((row) => row.state === "running").length;

    if (this.count) {
      this.count.textContent = rows.length
        ? `${visible.length} shown · ${rows.length} total · ${running} running`
        : "";
    }

    if (!rows.length) {
      if (!this.container.querySelector(".empty")) {
        this.container.replaceChildren(
          emptyState({
            iconName: "layers",
            title: "No instances yet",
            text: "Instances are disposable LXC containers managed by mvm. Create one from a profile and destroy it whenever you are done.",
            action: el("a", { class: "btn btn-primary", href: "#/create" }, [
              icon("plus"),
              el("span", { text: "Create the first instance" }),
            ]),
          }),
        );
      }
      return;
    }

    if (!visible.length) {
      if (!this.container.querySelector(".empty")) {
        this.container.replaceChildren(
          emptyState({
            iconName: "search",
            title: "No instances match",
            text: "Adjust the filter or the search query.",
          }),
        );
      }
      return;
    }

    if (this.container.querySelector(".empty")) this.container.replaceChildren();
    reconcile(this.container, visible, {
      key: (instance) => instance.name,
      create: () => buildCard(),
      update: (card, instance) => paintCard(card, instance),
    });
  },
};

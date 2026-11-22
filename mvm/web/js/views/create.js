/*
 * Create instance: profile picker with a live resource preview, optional GPU
 * lease, optional volume mounts, and a server-side dry-run plan.
 */

import { state, refreshNow } from "../store.js";
import { el, icon, toast, emptyState } from "../ui.js";
import { bytes, num } from "../format.js";
import * as api from "../api.js";

const NAME_RE = /^[a-z0-9][a-z0-9-]{0,37}$/;
const MOUNT_DEFAULT = "/workspace";

function profiles() {
  const payload = state.profiles;
  return payload && Array.isArray(payload.profiles) ? payload.profiles : [];
}

function gpus() {
  const payload = state.gpus;
  return payload && Array.isArray(payload.gpus) ? payload.gpus : [];
}

function volumes() {
  const payload = state.volumes;
  return payload && Array.isArray(payload.volumes) ? payload.volumes : [];
}

function field(label, control, hint = null, optional = false) {
  return el("label", { class: "field" }, [
    el("span", { class: "field-label" }, [
      el("span", { text: label }),
      optional ? el("span", { class: "optional", text: "optional" }) : null,
    ]),
    control,
    hint ? el("span", { class: "field-hint", text: hint }) : null,
  ]);
}

function pvRow(key, value, mono = false) {
  const row = el("div", { class: "pv-row" }, [
    el("span", { class: "pv-key", text: key }),
    el("span", { class: mono ? "pv-val mono" : "pv-val" }),
  ]);
  row.__value = row.lastElementChild;
  row.__value.textContent = value;
  return row;
}

/* -- view ---------------------------------------------------------------- */
export const createView = {
  mounted: false,
  loadedAt: 0,
  loading: false,
  profileName: null,
  gpuChoice: "none",
  selections: new Map(),
  plan: null,

  mount(root) {
    this.root = root;
    this.form = root.querySelector('[data-slot="create-form"]');
    this.preview = root.querySelector('[data-slot="create-preview"]');
    this.root.addEventListener("submit", (event) => event.preventDefault());
    this.buildSkeleton();
    this.loadOptions();
  },

  activate() {
    if (Date.now() - this.loadedAt > 30000) this.loadOptions();
    this.renderPreview();
  },

  /* -- data ------------------------------------------------------------ */
  async loadOptions() {
    if (this.loading) return;
    this.loading = true;
    try {
      const [profilesResult, gpusResult, volumesResult, instancesResult] = await Promise.allSettled([
        api.get("profiles", { timeout: 60000 }),
        api.get("gpus", { timeout: 60000 }),
        api.get("volumes", { timeout: 60000 }),
        api.get("instances", { timeout: 60000 }),
      ]);
      if (profilesResult.status === "fulfilled") state.profiles = profilesResult.value;
      if (gpusResult.status === "fulfilled") state.gpus = gpusResult.value;
      if (volumesResult.status === "fulfilled") state.volumes = volumesResult.value;
      if (instancesResult.status === "fulfilled") state.instances = instancesResult.value;

      const failures = [
        profilesResult.status === "rejected" ? `profiles: ${profilesResult.reason.message}` : null,
        gpusResult.status === "rejected" ? `gpus: ${gpusResult.reason.message}` : null,
        volumesResult.status === "rejected" ? `volumes: ${volumesResult.reason.message}` : null,
      ].filter(Boolean);
      if (failures.length) {
        toast("Some create options failed to load", { tone: "warn", detail: failures.join(" · ") });
      }
      this.loadedAt = Date.now();
      this.renderForm();
    } finally {
      this.loading = false;
    }
  },

  /* -- form ------------------------------------------------------------ */
  buildSkeleton() {
    this.form.replaceChildren(
      el("section", { class: "form-section" }, [
        el("div", { class: "form-section-head" }, [
          el("h2", { class: "section-title", text: "Identity" }),
          el("span", { class: "section-hint", text: "name and template" }),
        ]),
        el("div", { class: "skeleton", style: { height: "74px" } }),
      ]),
      el("section", { class: "form-section" }, [
        el("div", { class: "form-section-head" }, [
          el("h2", { class: "section-title", text: "Profile" }),
          el("span", { class: "section-hint", text: "loading…" }),
        ]),
        el("div", { class: "skeleton", style: { height: "120px" } }),
      ]),
    );
    this.preview.replaceChildren(
      el("div", { class: "preview-title" }, [icon("bolt"), el("span", { text: "Plan preview" })]),
      el("p", { class: "preview-empty", text: "Loading options…" }),
    );
  },

  renderForm() {
    const available = profiles();
    if (!available.length) {
      this.form.replaceChildren(
        emptyState({
          iconName: "alert",
          title: "Profiles unavailable",
          text: state.errors.profiles || "The API did not return any profiles. Check mvm-api.",
          action: el(
            "button",
            { class: "btn btn-primary", type: "button", on: { click: () => this.loadOptions() } },
            [icon("refresh"), el("span", { text: "Retry" })],
          ),
        }),
      );
      return;
    }

    if (!this.profileName || !available.some((profile) => profile.name === this.profileName)) {
      const preferred = available.find((profile) => profile.name === "standard") || available[0];
      this.profileName = preferred.name;
    }

    const nameInput = el("input", {
      class: "input",
      name: "name",
      attrs: {
        placeholder: "e.g. scratch-01",
        spellcheck: "false",
        autocomplete: "off",
        "aria-describedby": "create-help",
        maxlength: "38",
      },
      on: { input: () => this.renderPreview() },
    });
    const templateInput = el("input", {
      class: "input",
      name: "template",
      attrs: { placeholder: "default from config", spellcheck: "false", autocomplete: "off" },
      on: { input: () => this.renderPreview() },
    });

    const profileGrid = el("div", { class: "profile-grid", attrs: { role: "radiogroup", "aria-label": "Profile" } });
    for (const profile of available) {
      profileGrid.append(this.buildProfileCard(profile));
    }
    profileGrid.addEventListener("change", (event) => {
      const input = event.target.closest('input[name="profile"]');
      if (!input) return;
      this.profileName = input.value;
      for (const card of profileGrid.querySelectorAll(".profile-card")) {
        card.classList.toggle("is-selected", card.contains(input) && input.checked);
      }
      this.renderPreview();
    });

    const gpuSelect = el("select", {
      class: "select",
      name: "gpu",
      on: { change: () => {
        this.gpuChoice = gpuSelect.value;
        this.renderPreview();
      } },
    });
    gpuSelect.append(el("option", { value: "none", text: "No GPU" }));
    gpuSelect.append(el("option", { value: "auto", text: "Any available GPU (auto)" }));
    for (const gpu of gpus()) {
      const lease = gpu.lease;
      const holders = Array.isArray(gpu.leases) ? gpu.leases : [];
      gpuSelect.append(
        el("option", {
          value: gpu.lease_id || gpu.id,
          text: `${gpu.model || gpu.id} · ${gpu.lease_id}${
            holders.length
              ? ` (${holders.map((row) => `${row.instance}/${row.mode}`).join(", ")})`
              : ""
          }`,
        }),
      );
    }

    const volumePicks = el("div", { class: "volume-picks" });
    this.buildVolumePicks(volumePicks);

    const advanced = el("details", { class: "advanced" }, [
      el("summary", {}, [icon("chevron"), el("span", { text: "Advanced overrides" })]),
      el("div", { class: "advanced-body" }, [
        el("div", { class: "field-row" }, [
          field("Cores", el("input", { class: "input", name: "cores", type: "number", min: "1", placeholder: "from profile", on: { input: () => this.renderPreview() } })),
          field("Memory (MB)", el("input", { class: "input", name: "memory", type: "number", min: "128", step: "128", placeholder: "from profile", on: { input: () => this.renderPreview() } })),
        ]),
        el("div", { class: "field-row" }, [
          field("IP", el("input", { class: "input", name: "ip", attrs: { placeholder: "dhcp / manual / CIDR", spellcheck: "false" } })),
          field("Tags", el("input", { class: "input", name: "tags", attrs: { placeholder: "comma,separated", spellcheck: "false" } })),
        ]),
        el("label", { class: "switch" }, [
          el("input", { type: "checkbox", name: "onboot" }),
          el("span", { class: "switch-track" }),
          el("span", { class: "switch-text" }, [
            el("b", { text: "Start on boot" }),
            el("span", { text: "proxmox onboot flag" }),
          ]),
        ]),
      ]),
    ]);

    const nameError = el("p", { class: "field-error", hidden: true });

    this.form.replaceChildren(
      el("section", { class: "form-section" }, [
        el("div", { class: "form-section-head" }, [
          el("h2", { class: "section-title", text: "Identity" }),
          el("span", { class: "section-hint", text: "unique, lowercase" }),
        ]),
        el("div", { class: "field-row" }, [
          field("Name", nameInput, null),
          field("Template", templateInput, "volume id or filename", true),
        ]),
        el("p", { class: "field-hint", id: "create-help", text: "Lowercase letters, digits and dashes; must start with a letter or digit (max 38 chars)." }),
        nameError,
      ]),
      el("section", { class: "form-section" }, [
        el("div", { class: "form-section-head" }, [
          el("h2", { class: "section-title", text: "Profile" }),
          el("span", { class: "section-hint", text: "resource envelope" }),
        ]),
        profileGrid,
      ]),
      el("section", { class: "form-section" }, [
        el("div", { class: "form-section-head" }, [
          el("h2", { class: "section-title", text: "GPU" }),
          el("span", { class: "section-hint", text: `${gpus().length} in the fabric` }),
        ]),
        field("Lease", gpuSelect, "A GPU is passed through exclusively; shared mode is set by the mvm config."),
      ]),
      el("section", { class: "form-section" }, [
        el("div", { class: "form-section-head" }, [
          el("h2", { class: "section-title", text: "Volumes" }),
          el("span", { class: "section-hint", text: "optional" }),
        ]),
        volumePicks,
      ]),
      advanced,
    );

    this.nameInput = nameInput;
    this.nameError = nameError;
    this.gpuSelect = gpuSelect;
    this.volumePicks = volumePicks;
    this.advanced = advanced;
    this.renderPreview();
  },

  buildProfileCard(profile) {
    const input = el("input", {
      type: "radio",
      name: "profile",
      value: profile.name,
      checked: profile.name === this.profileName,
    });
    const card = el(
      "label",
      { class: `profile-card${profile.name === this.profileName ? " is-selected" : ""}` },
      [
        input,
        el("span", { class: "profile-name" }, [
          el("span", { text: profile.name }),
          profile.gpu ? el("span", { class: "gpu-tag", text: "gpu" }) : null,
        ]),
        el("span", { class: "profile-desc", text: profile.description || "" }),
        el("span", { class: "profile-specs" }, [
          el("span", { class: "spec" }, [icon("cpu"), el("span", { text: `${num(profile.cores)} cores` })]),
          el("span", { class: "spec" }, [icon("memory"), el("span", { text: `${num(profile.memory_gb)} GB` })]),
          el("span", { class: "spec" }, [icon("disk"), el("span", { text: `${num(profile.disk_gb)} GB` })]),
          el("span", { class: "spec" }, [icon("gpu"), el("span", { text: profile.gpu ? "1 GPU" : "no GPU" })]),
        ]),
      ],
    );
    return card;
  },

  buildVolumePicks(container) {
    const list = volumes();
    if (!list.length) {
      container.replaceChildren(
        el("p", { class: "field-hint", text: "No volumes exist yet. Create one from the Volumes view." }),
      );
      return;
    }
    container.replaceChildren();
    for (const volume of list) {
      const attachedTo = Array.isArray(volume.attached_to) ? volume.attached_to : [];
      const blocked = attachedTo.length > 0 && !volume.shared;
      const checkbox = el("input", {
        type: "checkbox",
        value: volume.name,
        id: `vol-pick-${volume.name}`,
        disabled: blocked,
        on: {
          change: () => {
            if (checkbox.checked) {
              this.selections.set(volume.name, mountInput.value || MOUNT_DEFAULT);
              mountInput.disabled = false;
            } else {
              this.selections.delete(volume.name);
              mountInput.disabled = true;
            }
            row.classList.toggle("is-selected", checkbox.checked);
            this.renderPreview();
          },
        },
      });
      const mountInput = el("input", {
        class: "input",
        type: "text",
        value: "/workspace",
        disabled: true,
        attrs: { "aria-label": `Mount path for ${volume.name}`, spellcheck: "false" },
        on: {
          input: () => {
            if (checkbox.checked) {
              this.selections.set(volume.name, mountInput.value);
              this.renderPreview();
            }
          },
        },
      });
      const subtitle = [
        volume.path,
        volume.shared ? "shared" : null,
        volume.exists === false ? "directory missing" : null,
        attachedTo.length ? `attached to ${attachedTo.join(", ")}` : null,
      ]
        .filter(Boolean)
        .join(" · ");

      const row = el("div", { class: `volume-pick${blocked ? " is-attached" : ""}` }, [
        checkbox,
        el("label", { class: "pick-name", attrs: { for: `vol-pick-${volume.name}` } }, [
          el("b", { text: volume.name }),
          el("span", { class: "pick-sub", text: subtitle }),
        ]),
        mountInput,
      ]);
      container.append(row);
    }
  },

  /* -- preview --------------------------------------------------------- */
  selectedProfile() {
    return profiles().find((profile) => profile.name === this.profileName) || null;
  },

  readOverrides() {
    if (!this.form) return {};
    const get = (name) => {
      const node = this.form.elements.namedItem(name);
      return node ? String(node.value ?? "").trim() : "";
    };
    return {
      cores: get("cores"),
      memory: get("memory"),
      ip: get("ip"),
      tags: get("tags"),
      template: get("template"),
      onboot: Boolean(this.form.elements.namedItem("onboot") && this.form.elements.namedItem("onboot").checked),
    };
  },

  buildPayload(dryRun) {
    const profile = this.selectedProfile();
    const overrides = this.readOverrides();
    const payload = {
      name: this.nameInput ? this.nameInput.value.trim() : "",
      profile: profile ? profile.name : "",
      start: true,
      dry_run: Boolean(dryRun),
    };
    if (overrides.cores) payload.cores = Number(overrides.cores);
    if (overrides.memory) payload.memory = Number(overrides.memory);
    if (overrides.ip) payload.ip = overrides.ip;
    if (overrides.tags) payload.tags = overrides.tags;
    if (overrides.template) payload.template = overrides.template;
    if (overrides.onboot) payload.onboot = true;
    if (this.gpuChoice && this.gpuChoice !== "none") payload.gpu = this.gpuChoice;

    const mounts = [];
    for (const [name, mountPath] of this.selections.entries()) {
      mounts.push({ name, mount_path: (mountPath || MOUNT_DEFAULT).trim() || MOUNT_DEFAULT });
    }
    if (mounts.length) payload.volumes = mounts;
    return payload;
  },

  validate(payload) {
    if (!NAME_RE.test(payload.name)) {
      return "Name must be lowercase letters, digits and dashes, starting with a letter or digit.";
    }
    if (!payload.profile) return "Pick a profile.";
    for (const mount of payload.volumes || []) {
      if (!mount.mount_path.startsWith("/") || mount.mount_path.includes(":")) {
        return `Mount path for ${mount.name} must be absolute and cannot contain ':'.`;
      }
    }
    return null;
  },

  renderPreview() {
    if (!this.preview) return;
    const payload = this.buildPayload(false);
    const profile = this.selectedProfile();
    const overrides = this.readOverrides();
    const gpuLabel =
      this.gpuChoice === "none"
        ? "none"
        : this.gpuChoice === "auto"
          ? "any available"
          : this.gpuChoice;

    const rows = el("div", { class: "pv-rows" }, [
      pvRow("Name", payload.name || "—", true),
      pvRow("Profile", payload.profile || "—"),
      pvRow(
        "Cores",
        overrides.cores ? `${overrides.cores} (override)` : profile ? `${num(profile.cores)}` : "—",
      ),
      pvRow(
        "Memory",
        overrides.memory
          ? `${num(Number(overrides.memory) / 1024)} GB (override)`
          : profile
            ? `${num(profile.memory_gb)} GB`
            : "—",
      ),
      pvRow("Disk", profile ? `${num(profile.disk_gb)} GB` : "—"),
      pvRow("GPU", gpuLabel, this.gpuChoice !== "none" && this.gpuChoice !== "auto"),
      pvRow(
        "Volumes",
        this.selections.size
          ? Array.from(this.selections.entries())
              .map(([name, path]) => `${name}:${path || MOUNT_DEFAULT}`)
              .join(", ")
          : "none",
      ),
    ]);

    const error = this.validate(payload);
    if (this.nameError) {
      this.nameError.hidden = !error;
      this.nameError.textContent = error || "";
    }
    if (this.nameInput) {
      this.nameInput.setAttribute("aria-invalid", error ? "true" : "false");
    }

    const dryRunButton = el(
      "button",
      {
        class: "btn",
        type: "button",
        on: { click: (event) => this.handleDryRun(event.currentTarget) },
      },
      [icon("bolt"), el("span", { text: "Dry run" })],
    );
    const createButton = el(
      "button",
      {
        class: "btn btn-primary",
        type: "button",
        on: { click: (event) => this.handleCreate(event.currentTarget, createButton) },
      },
      [icon("plus"), el("span", { text: "Create instance" })],
    );
    const reloadButton = el(
      "button",
      {
        class: "btn btn-ghost btn-sm",
        type: "button",
        on: { click: () => this.loadOptions() },
      },
      [icon("refresh"), el("span", { text: "Reload options" })],
    );

    const planBlock = el("div", { class: "plan-block", hidden: true });
    this.planBlock = planBlock;

    this.preview.replaceChildren(
      el("div", { class: "preview-title" }, [icon("bolt"), el("span", { text: "Plan preview" })]),
      rows,
      el("div", { class: "preview-actions" }, [createButton, dryRunButton, reloadButton]),
      planBlock,
    );

    if (this.plan) this.renderPlan(this.plan);
  },

  renderPlan(plan) {
    if (!this.planBlock) return;
    const warnings = Array.isArray(plan.warnings) ? plan.warnings : [];
    const commands = Array.isArray(plan.commands) ? plan.commands : [];
    const detailRows = el("div", { class: "pv-rows" }, [
      pvRow("Result", String(plan.result || "dry-run")),
      pvRow("Node", String(plan.node || "—")),
      pvRow("VMID", String(plan.vmid ?? "—")),
      pvRow("Template", String(plan.template || "—"), true),
      pvRow(
        "Resources",
        `${num(plan.cores)} cores · ${num(plan.memory_mb)} MB · ${num(plan.disk_gb)} GB`,
      ),
      pvRow("GPU", plan.gpu_id ? `${plan.gpu_id} (${plan.gpu_mode || "exclusive"})` : "none"),
    ]);

    const nodes = [
      el("div", { class: "plan-head" }, [
        el("span", { text: "Dry-run plan" }),
        el("span", { text: plan.dry_run ? "nothing executed" : "executed" }),
      ]),
      detailRows,
    ];
    if (commands.length) {
      nodes.push(
        el(
          "pre",
          { class: "code-block" },
          commands
            .map(
              (command) =>
                `# ${command.description}\n${(command.argv || []).join(" ")}`,
            )
            .join("\n"),
        ),
      );
    }
    if (warnings.length) {
      for (const warning of warnings) {
        nodes.push(el("div", { class: "preview-warn" }, [icon("alert"), el("span", { text: warning })]));
      }
    }
    this.planBlock.replaceChildren(...nodes);
    this.planBlock.hidden = false;
  },

  async handleDryRun(button) {
    const payload = this.buildPayload(true);
    const error = this.validate(payload);
    if (error) {
      toast("Cannot preview yet", { tone: "warn", detail: error });
      return;
    }
    button.classList.add("is-busy");
    button.disabled = true;
    try {
      const plan = await api.post("instances", payload, { timeout: 180000 });
      this.plan = plan;
      this.renderPlan(plan);
      toast("Dry run complete", {
        tone: "ok",
        detail: `${plan.node} · vmid ${plan.vmid} · nothing was created`,
      });
    } catch (reason) {
      toast("Dry run failed", { tone: "error", detail: reason.message });
    } finally {
      button.classList.remove("is-busy");
      button.disabled = false;
    }
  },

  async handleCreate(button) {
    const payload = this.buildPayload(false);
    const error = this.validate(payload);
    if (error) {
      toast("Cannot create yet", { tone: "warn", detail: error });
      if (this.nameInput) this.nameInput.focus();
      return;
    }
    button.classList.add("is-busy");
    button.disabled = true;
    try {
      const result = await api.post("instances", payload, { timeout: 300000 });
      toast("Instance created", {
        tone: "ok",
        detail: `${result.name} · vmid ${result.vmid} on ${result.node}`,
      });
      refreshNow();
      window.location.hash = "#/instances";
    } catch (reason) {
      toast("Create failed", { tone: "error", detail: reason.message });
    } finally {
      button.classList.remove("is-busy");
      button.disabled = false;
    }
  },
};

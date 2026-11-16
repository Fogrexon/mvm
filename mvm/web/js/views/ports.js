/*
 * Ports: where each published port actually routes to.
 *
 * A mapping forwards one guest port to one port of this node's tailnet address
 * (via `tailscale serve`). This view answers the two questions the CLI answers
 * with `mvm port ls --verify`:
 *
 *   - what does this port point AT?  (routing target: <guest-ip>:<guest-port>)
 *   - can I click through to it?     (the tailnet URL, opened in a new tab)
 *
 * It also surfaces drift: a serve entry that vanished, was retargeted by hand,
 * or a mapping whose guest port is not answering.
 */

import { state, refreshNow } from "../store.js";
import {
  el,
  icon,
  emptyState,
  confirmDialog,
  toast,
  openFormModal,
  fieldValue,
} from "../ui.js";
import { num } from "../format.js";
import * as api from "../api.js";

const MODE_LABEL = {
  https: "HTTPS",
  http: "HTTP",
  tcp: "TCP",
  "tls-tcp": "TLS→TCP",
};

function portRows() {
  const payload = state.ports;
  const rows = payload && Array.isArray(payload.ports) ? payload.ports : [];
  return rows.slice().sort((a, b) => {
    const inst = String(a.instance).localeCompare(String(b.instance));
    return inst !== 0 ? inst : Number(a.guest_port) - Number(b.guest_port);
  });
}

function instanceRows() {
  const payload = state.instances;
  return payload && Array.isArray(payload.instances) ? payload.instances : [];
}

function isWebMode(mode) {
  return mode === "https" || mode === "http";
}

/** A human label for the current health of one mapping. */
function stateFor(row) {
  if (row.drift) return { tone: "red", text: "drift" };
  if (row.live === false) return { tone: "orange", text: "not served" };
  if (row.exposed === false) return { tone: "orange", text: "guest down" };
  return { tone: "green", text: "live" };
}

function field(label, control, hint = null) {
  return el("label", { class: "field" }, [
    el("span", { class: "field-label" }, [el("span", { text: label })]),
    control,
    hint ? el("span", { class: "field-hint", text: hint }) : null,
  ]);
}

/** Shorten a URL for the table cell: keep scheme + host, hide the vanity path. */
function compactUrl(url, row) {
  if (!url) return "—";
  try {
    const parsed = new URL(url);
    const port = parsed.port ? `:${parsed.port}` : "";
    const path = row.path && row.path !== "/" ? row.path : "/";
    return `${parsed.protocol}//${parsed.hostname}${port}${path}`;
  } catch {
    return url;
  }
}

/* -- routing rows --------------------------------------------------------- */
function buildRow() {
  const refs = {};
  refs.tr = el("tr", { class: "pf-table-row port-row" });

  refs.instance = el("a", { class: "port-instance", href: "#/instances" });
  refs.mode = el("span", { class: "pf-label port-mode" });
  refs.route = el("div", { class: "port-route" });
  refs.state = el("span", { class: "pf-label port-state" });
  refs.link = el("a", {
    class: "port-url",
    attrs: { target: "_blank", rel: "noopener noreferrer" },
  });
  refs.actions = el("div", { class: "row-actions" });

  refs.copy = el("button", {
    class: "pf-button pf-m-secondary pf-m-small",
    type: "button",
    dataset: { action: "copy" },
    attrs: { "aria-label": "Copy URL" },
  }, [icon("copy")]);
  refs.unmap = el("button", {
    class: "pf-button pf-m-danger pf-m-small",
    type: "button",
    dataset: { action: "unmap" },
    attrs: { "aria-label": "Unpublish" },
  }, [icon("unlink")]);
  refs.actions.append(refs.copy, refs.unmap);

  refs.cells = {
    instance: el("td", { class: "pf-table-cell col-port-instance" }, [refs.instance]),
    mode: el("td", { class: "pf-table-cell col-port-mode" }, [refs.mode]),
    route: el("td", { class: "pf-table-cell col-port-route" }, [refs.route]),
    state: el("td", { class: "pf-table-cell col-port-state" }, [refs.state]),
    url: el("td", { class: "pf-table-cell col-port-url" }, [refs.link]),
    actions: el("td", { class: "pf-table-cell col-port-actions" }, [refs.actions]),
  };
  refs.tr.append(
    refs.cells.instance, refs.cells.mode, refs.cells.route,
    refs.cells.state, refs.cells.url, refs.cells.actions,
  );
  return refs;
}

function paintRow(refs, row) {
  const st = stateFor(row);
  refs.tr.dataset.id = String(row.id);
  refs.tr.dataset.instance = String(row.instance);
  refs.instance.textContent = String(row.instance);
  refs.instance.title = `Show ${row.instance}`;

  refs.mode.textContent = MODE_LABEL[row.mode] || String(row.mode || "").toUpperCase();
  refs.mode.dataset.mode = String(row.mode || "");

  // The routing destination: <guest-ip>:<guest-port> → <tailnet-host>:<port>
  const target = row.target || "—";
  const host = row.host || "";
  const tn = Number(row.tailnet_port);
  const suffix = tn === 443 ? "" : `:${tn}`;
  refs.route.replaceChildren(
    el("code", { class: "port-route-from", text: target, title: `Container address ${target}` }),
    el("span", { class: "port-route-arrow", text: "→", title: "routes to" }),
    el("code", { class: "port-route-to", text: `${host}${suffix}`, title: `Tailnet address ${host}${suffix}` }),
  );

  refs.state.textContent = st.text;
  refs.state.className = `pf-label port-state pf-m-${st.tone}`;

  const url = row.url || "";
  refs.link.href = url;
  // Keep the cell readable: show a compact form, full URL in the title.
  refs.link.textContent = compactUrl(url, row);
  refs.link.title = isWebMode(row.mode)
    ? `Open ${url} in a new tab`
    : `${url} — raw TCP, connect with the matching client`;
  refs.link.classList.toggle("is-tcp", !isWebMode(row.mode));
  if (!isWebMode(row.mode)) refs.link.removeAttribute("target");

  refs.copy.dataset.url = url;
}

/* -- view ----------------------------------------------------------------- */
export const portsView = {
  mounted: false,
  endpoints: [
    { name: "ports", maxAgeMs: 4000 },
    { name: "instances", maxAgeMs: 8000 },
    { name: "health", maxAgeMs: 15000 },
  ],

  mount(root) {
    this.root = root;
    this.container = root.querySelector('[data-slot="ports"]');
    this.meta = root.querySelector('[data-slot="ports-meta"]');

    const publish = root.querySelector('[data-action="new-port"]');
    if (publish) publish.addEventListener("click", () => this.openPublish());
    const verify = root.querySelector('[data-action="verify-ports"]');
    if (verify) verify.addEventListener("click", () => this.verify());

    if (this.container) this.container.addEventListener("click", (e) => this.onClick(e));
    this.render();
  },

  update() {
    if (this.root) this.render();
  },

  async verify() {
    try {
      await api.get("ports?verify=true", { timeout: 30000 });
      toast("Checked against tailscale serve", { tone: "ok" });
      refreshNow();
    } catch (error) {
      toast("Verification failed", { tone: "error", detail: error.message });
    }
  },

  async onClick(event) {
    const copy = event.target.closest('[data-action="copy"]');
    if (copy) {
      const url = copy.dataset.url || "";
      try {
        await navigator.clipboard.writeText(url);
        toast("URL copied", { tone: "ok", detail: url });
      } catch {
        toast("Could not copy", { tone: "warn", detail: url });
      }
      return;
    }

    const unmap = event.target.closest('[data-action="unmap"]');
    if (unmap) {
      const tr = unmap.closest("tr");
      const id = tr && tr.dataset.id;
      const instance = tr && tr.dataset.instance;
      if (!id) return;
      const ok = await confirmDialog({
        title: "Unpublish this port?",
        description: `The tailnet listener for ${instance} will be removed. The container keeps running.`,
        confirmLabel: "Unpublish",
        danger: true,
      });
      if (!ok) return;
      try {
        await api.del(`ports/${id}`);
        toast("Port unpublished", { tone: "ok" });
        refreshNow();
      } catch (error) {
        toast("Could not unpublish", { tone: "error", detail: error.message });
      }
    }
  },

  openPublish() {
    const instances = instanceRows().map((row) => row.name);
    const select = el(
      "select",
      { class: "select", name: "instance" },
      instances.map((name) =>
        el("option", { value: name, text: name }),
      ),
    );
    const guestPort = el("input", {
      class: "input",
      name: "guest_port",
      type: "number",
      attrs: { placeholder: "8080", min: "1", max: "65535" },
    });
    const tailnetPort = el("input", {
      class: "input",
      name: "tailnet_port",
      type: "number",
      attrs: { placeholder: "auto (ports.range)", min: "1", max: "65535" },
    });
    const mode = el("select", { class: "select", name: "mode" },
      ["https", "http", "tcp", "tls-tcp"].map((value) =>
        el("option", { value, text: value, selected: value === "https" }),
      ),
    );
    const path = el("input", {
      class: "input",
      name: "path",
      value: "/",
      attrs: { spellcheck: "false" },
    });

    openFormModal({
      title: "Publish a port",
      subtitle: "Forward a container port onto a port of this node's tailnet address.",
      fields: [
        field("Instance", select),
        field("Guest port", guestPort, "The port the process listens on inside the container"),
        field("Tailnet port", tailnetPort, "Leave blank to allocate one from ports.range"),
        field("Transport", mode, "https gets a certificate from Tailscale automatically"),
        field("URL path", path, "For https/http, e.g. /api. Ignored for tcp"),
      ],
      submitLabel: "Publish",
      async onSubmit(form) {
        const instance = fieldValue(form, "instance");
        const raw = fieldValue(form, "guest_port");
        if (!instance) throw new Error("Pick an instance");
        const gp = Number(raw);
        if (!gp || gp < 1 || gp > 65535) throw new Error("Guest port must be 1-65535");
        const body = {
          instance,
          guest_port: gp,
          mode: fieldValue(form, "mode") || "https",
          path: fieldValue(form, "path") || "/",
        };
        const tp = fieldValue(form, "tailnet_port");
        if (tp) body.tailnet_port = Number(tp);
        const result = await api.post("ports", body, { timeout: 180000 });
        toast("Published", {
          tone: "ok",
          detail: result && result.url ? result.url : `${instance}:${gp}`,
        });
        refreshNow();
      },
    });
  },

  render() {
    if (!this.container) return;
    const rows = portRows();
    const drifting = rows.filter((row) => row.drift || row.live === false).length;

    if (this.meta) {
      this.meta.textContent = rows.length
        ? `${num(rows.length)} published${drifting ? ` · ${num(drifting)} need attention` : ""}`
        : "";
    }

    if (!rows.length) {
      if (!this.container.querySelector(".empty")) {
        this.container.replaceChildren(
          emptyState({
            iconName: "link",
            title: "Nothing published yet",
            text: "Publish a container port to reach it at https://<node>.<tailnet>:<port>/ from any device on your tailnet.",
            action: el(
              "button",
              { class: "pf-button pf-m-primary", type: "button",
                dataset: { action: "empty-publish" } },
              [icon("plus"), el("span", { text: "Publish a port" })],
            ),
          }),
        );
        const btn = this.container.querySelector('[data-action="empty-publish"]');
        if (btn) btn.addEventListener("click", () => this.openPublish());
      }
      return;
    }

    if (this.container.querySelector(".empty")) this.container.replaceChildren();

    // Rebuild a table when the row set changes; otherwise update in place.
    const key = rows.map((row) => `${row.id}:${row.instance}`).join("|");
    if (this.tableKey !== key) {
      const head = el("thead", {}, [
        el("tr", {}, [
          el("th", { scope: "col", text: "Instance" }),
          el("th", { scope: "col", text: "Transport" }),
          el("th", { scope: "col", text: "Routes to" }),
          el("th", { scope: "col", text: "State" }),
          el("th", { scope: "col", text: "Open" }),
          el("th", { scope: "col", text: "" }),
        ]),
      ]);
      this.tbody = el("tbody", {});
      const colgroup = el("colgroup", {}, [
        el("col", { attrs: { style: "width:13%" } }),   // instance
        el("col", { attrs: { style: "width:8%" } }),    // transport
        el("col", { attrs: { style: "width:34%" } }),   // routes to
        el("col", { attrs: { style: "width:7%" } }),    // state
        el("col", { attrs: { style: "width:30%" } }),   // open (URL)
        el("col", { attrs: { style: "width:8%" } }),    // actions
      ]);
      this.table = el("table", { class: "pf-table port-table" },
        [colgroup, head, this.tbody]);
      this.container.replaceChildren(el("div", { class: "pf-table-wrap" }, [this.table]));
      this.rows = new Map();
      this.tableKey = key;
    }

    const seen = new Set();
    // eslint-disable-next-line no-restricted-syntax
    for (const row of rows) {
      seen.add(String(row.id));
      let refs = this.rows.get(String(row.id));
      if (!refs) {
        refs = buildRow();
        this.rows.set(String(row.id), refs);
      }
      paintRow(refs, row);
      this.tbody.append(refs.tr); // re-appends in the sorted order
    }
    // eslint-disable-next-line no-restricted-syntax
    for (const [id, refs] of this.rows) {
      if (!seen.has(id)) {
        refs.tr.remove();
        this.rows.delete(id);
      }
    }
  },
};

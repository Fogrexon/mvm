/*
 * PatternFly-style data table for instances: sortable columns, bulk select,
 * expandable detail rows, row kebab and pagination.
 *
 * Pagination (not virtual scrolling) is the PatternFly pattern for large data
 * sets: the DOM never holds more than one page of rows, "select all" in the
 * header applies to the current page, and the toolbar's bulk selector can span
 * all filtered rows.
 */

import { el, icon, openMenu } from "../../ui.js";
import { relTime, num } from "../../format.js";

export const PER_PAGE_OPTIONS = [10, 20, 50, 100];
export const TOTAL_COLUMNS = 13; // expand + check + 10 data columns + actions

const COLUMNS = [
  { key: "name", label: "Instance", cls: "col-name" },
  { key: "state", label: "Status", cls: "col-state" },
  { key: "vmid", label: "VMID", cls: "col-vmid pf-m-num" },
  { key: "profile", label: "Profile", cls: "col-profile" },
  { key: "node", label: "Node", cls: "col-node" },
  { key: "provider", label: "Provider", cls: "col-provider" },
  { key: "gpu", label: "GPU", cls: "col-gpu" },
  { key: "cores", label: "CPU / Mem", cls: "col-specs pf-m-num" },
  { key: "mounts", label: "Mounts", cls: "col-mounts pf-m-num" },
  { key: "age", label: "Age", cls: "col-age" },
];

function stateTone(stateText) {
  switch (String(stateText || "").toLowerCase()) {
    case "running":
      return "pf-m-green";
    case "stopped":
      return "pf-m-grey";
    case "missing":
    case "error":
    case "failed":
      return "pf-m-red";
    case "unknown":
      return "pf-m-orange";
    default:
      return "pf-m-grey";
  }
}

function pageList(current, total) {
  if (total <= 7) return Array.from({ length: total }, (_, index) => index + 1);
  const items = [1];
  const start = Math.max(2, current - 1);
  const end = Math.min(total - 1, current + 1);
  if (start > 2) items.push("gap");
  for (let page = start; page <= end; page += 1) items.push(page);
  if (end < total - 1) items.push("gap");
  items.push(total);
  return items;
}

/* -- rows ----------------------------------------------------------------- */
function expandToggle(name) {
  const button = el(
    "button",
    {
      class: "pf-table-toggle",
      type: "button",
      attrs: { "aria-label": `Expand details for ${name}`, "aria-expanded": "false" },
    },
    [icon("chevron")],
  );
  return button;
}

function buildRow() {
  const refs = {};
  refs.expand = expandToggle("instance");
  refs.check = el("input", { class: "row-check", type: "checkbox", attrs: { "aria-label": "Select instance" } });
  refs.name = el("span", { class: "pf-table-name-text" });
  refs.nameButton = el(
    "button",
    { class: "pf-table-name-button", type: "button" },
    [refs.name],
  );
  refs.problem = el("span", { class: "pf-table-problem", hidden: true }, [icon("alert")]);
  // How many tailnet ports this instance publishes; clicking goes to the
  // Ports view. Hidden for instances that publish nothing.
  refs.portsChip = el(
    "a",
    {
      class: "pf-label pf-m-blue pf-table-ports-chip",
      href: "#/ports",
      hidden: true,
      attrs: { title: "Published on the tailnet" },
    },
    [icon("link"), el("span", { class: "pf-table-ports-count" })],
  );
  refs.state = el("span", { class: "pf-label state-pill" });
  refs.vmid = el("span", { class: "pf-table-mono" });
  refs.profile = el("span");
  refs.node = el("span");
  refs.provider = el("span");
  refs.gpu = el("span", { class: "pf-table-mono" });
  refs.specs = el("span", { class: "pf-table-mono" });
  refs.mounts = el("span");
  refs.age = el("span");
  refs.kebab = el(
    "button",
    { class: "pf-table-kebab", type: "button", attrs: { "aria-label": "Row actions", "aria-haspopup": "menu" } },
    [icon("ellipsis")],
  );

  const cell = (cls, children, label) => {
    const node = el("td", { class: `pf-table-cell ${cls}`.trim() }, children);
    node.dataset.label = label;
    return node;
  };

  refs.tr = el("tr", { class: "pf-table-row", attrs: { tabindex: "-1" } }, [
    cell("pf-table-toggle-cell", [refs.expand], ""),
    cell("pf-table-check-cell", [refs.check], ""),
    el("th", { class: "pf-table-cell col-name", attrs: { scope: "row" } }, [
      refs.nameButton, refs.portsChip, refs.problem,
    ]),
    cell("col-state", [refs.state], "Status"),
    cell("col-vmid", [refs.vmid], "VMID"),
    cell("col-profile", [refs.profile], "Profile"),
    cell("col-node", [refs.node], "Node"),
    cell("col-provider", [refs.provider], "Provider"),
    cell("col-gpu", [refs.gpu], "GPU"),
    cell("col-specs", [refs.specs], "CPU / Mem"),
    cell("col-mounts", [refs.mounts], "Mounts"),
    cell("col-age", [refs.age], "Age"),
    cell("pf-table-kebab-cell", [refs.kebab], ""),
  ]);
  refs.tr.__refs = refs;
  return refs.tr;
}

function paintRow(tr, entry, view) {
  const refs = tr.__refs;
  const instance = entry.instance;
  const stateText = String(instance.state || "unknown");
  const selected = view.selected.has(instance.name);
  const expanded = view.expanded.has(instance.name);

  tr.dataset.key = instance.name;
  tr.dataset.state = stateText === "running" ? "running" : stateText === "stopped" ? "stopped" : "other";
  tr.classList.toggle("is-selected", selected);
  tr.classList.toggle("is-focused", view.focusedKey === instance.name);
  tr.classList.toggle("pf-m-expanded", expanded);
  tr.dataset.key = instance.name;

  setText(refs.name, instance.name);
  refs.nameButton.dataset.name = instance.name;
  refs.nameButton.dataset.expand = instance.name;
  refs.nameButton.title = `Expand details for ${instance.name}`;
  refs.nameButton.setAttribute("aria-expanded", expanded ? "true" : "false");

  refs.expand.dataset.expand = instance.name;
  refs.expand.setAttribute("aria-label", `${expanded ? "Collapse" : "Expand"} details for ${instance.name}`);
  refs.expand.setAttribute("aria-expanded", expanded ? "true" : "false");

  refs.check.checked = selected;
  refs.check.dataset.name = instance.name;
  refs.check.setAttribute("aria-label", `Select ${instance.name}`);

  refs.state.className = `pf-label state-pill ${stateTone(stateText)}`;
  setText(refs.state, stateText);

  setText(refs.vmid, instance.vmid === undefined || instance.vmid === null ? "—" : String(instance.vmid));
  setText(refs.profile, instance.profile || "—");
  setText(refs.node, instance.node || "—");
  setText(refs.provider, instance.provider || "local");
  refs.provider.title = entry.problem && String(entry.problem).startsWith("provider") ? entry.problem : instance.provider || "";
  refs.provider.dataset.down = entry.problem && String(entry.problem).startsWith("provider") ? "true" : "false";

  setText(refs.gpu, instance.gpu_id || "—");
  refs.gpu.title = instance.gpu_id ? `${instance.gpu_id} · ${instance.gpu_mode || "exclusive"}` : "";

  const specs = [
    entry.specs.cores === null ? "—" : `${entry.specs.cores}c`,
    entry.specs.memoryGb === null ? "—" : `${num(entry.specs.memoryGb)} GB`,
    entry.specs.diskGb === null ? "—" : `${num(entry.specs.diskGb)} GB`,
  ];
  setText(refs.specs, specs.join(" / "));
  refs.specs.title = `CPU / memory / disk: ${specs.join(" / ")}`;

  setText(refs.mounts, entry.mounts.length ? String(entry.mounts.length) : "—");
  refs.mounts.title = entry.mounts.map((mount) => `${mount.volumeName} → ${mount.mountPath}`).join("\n");

  setText(refs.age, instance.created_at ? relTime(instance.created_at) : "—");
  refs.age.title = instance.created_at || "";

  refs.problem.hidden = !entry.problem;
  const portCount = Array.isArray(entry.ports) ? entry.ports.length : 0;
  refs.portsChip.hidden = portCount === 0;
  if (portCount) {
    refs.portsChip.querySelector(".pf-table-ports-count").textContent = String(portCount);
    const tailnet = entry.ports
      .map((port) => `:${port.tailnet_port}`)
      .join(", ");
    refs.portsChip.title = `${portCount} published port${portCount === 1 ? "" : "s"} (${tailnet})`;
    refs.portsChip.setAttribute(
      "aria-label",
      `${portCount} published port${portCount === 1 ? "" : "s"} on the tailnet`,
    );
  }

  refs.problem.title = entry.problem || "";
  refs.kebab.dataset.kebab = instance.name;
  refs.kebab.setAttribute("aria-label", `Actions for ${instance.name}`);
}

/** "192.0.2.200:8080 → node.example.ts.net:10030" for one mapping. */
function portRouteText(port) {
  const target = port.target || "—";
  const host = port.host || "";
  const tn = Number(port.tailnet_port);
  const suffix = tn === 443 ? "" : `:${tn}`;
  return `${target} → ${host}${suffix}`;
}

/**
 * Published ports of one instance, rendered inside its expanded detail row:
 * transport, the routing destination, and the tailnet URL as a real link.
 * Returns null when the instance publishes nothing.
 */
function buildPortsBlock(entry) {
  const ports = Array.isArray(entry.ports) ? entry.ports : [];
  if (!ports.length) return null;

  const rows = ports.map((port) => {
    const web = port.mode === "https" || port.mode === "http";
    const url = port.url || "";
    const link = url
      ? el("a", {
          class: `pf-table-port-url${web ? "" : " is-tcp"}`,
          attrs: web
            ? { href: url, target: "_blank", rel: "noopener noreferrer", title: `Open ${url}` }
            : { href: url, title: `${url} — raw TCP, use the matching client` },
          text: url,
        })
      : el("span", { text: "—" });

    return el("li", { class: "pf-table-port" }, [
      el("span", { class: "pf-label pf-m-blue pf-table-port-mode",
                   text: String(port.mode || "").toUpperCase() }),
      el("code", { class: "pf-table-port-route", text: portRouteText(port),
                   title: portRouteText(port) }),
      link,
      port.drift
        ? el("span", { class: "pf-label pf-m-red", text: "drift" })
        : null,
    ]);
  });

  return el("div", { class: "pf-table-detail-ports" }, [
    el("p", { class: "pf-table-detail-label", text: "Published ports" }),
    el("ul", { class: "pf-table-port-list" }, rows),
  ]);
}

function buildDetailRow(entry, view) {
  const instance = entry.instance;
  const definitions = [
    ["State", instance.state || "unknown"],
    ["Provider", instance.provider || "local"],
    ["Profile", instance.profile || "—"],
    ["CPU / memory / disk", `${entry.specs.cores ?? "—"} cores · ${entry.specs.memoryGb ?? "—"} GB · ${entry.specs.diskGb ?? "—"} GB`],
    ["GPU", instance.gpu_id ? `${instance.gpu_id} (${instance.gpu_mode || "exclusive"})` : "—"],
    ["Created", instance.created_at ? `${relTime(instance.created_at)} · ${instance.created_at}` : "—"],
  ];
  if (entry.problem) definitions.push(["Attention", entry.problem]);

  const grid = el(
    "dl",
    { class: "pf-table-detail-grid" },
    definitions.flatMap(([label, value]) => [el("dt", { text: label }), el("dd", { text: String(value) })]),
  );

  const mounts = entry.mounts.length
    ? el(
        "div",
        { class: "pf-table-detail-mounts" },
        entry.mounts.map((mount) =>
          el("span", { class: "pf-label pf-m-blue" }, [el("span", { text: `${mount.volumeName} → ${mount.mountPath}` })]),
        ),
      )
    : null;

  const actions = el("div", { class: "pf-table-detail-actions" }, [
    instance.state === "running"
      ? actionButton("stop", "stop", "Stop", instance.name)
      : actionButton("start", "play", "Start", instance.name),
    instance.state === "running" ? actionButton("restart", "restart", "Restart", instance.name) : null,
    actionButton("destroy", "trash", "Destroy", instance.name, "pf-m-danger"),
    actionButton("shell", "terminal", "Copy shell command", instance.name, "pf-m-link"),
  ]);

  const shellHint = el("code", { class: "pf-table-shell", text: `mvm enter ${instance.name}` });

  const cell = el(
    "td",
    { class: "pf-table-expand-cell", attrs: { colspan: String(TOTAL_COLUMNS) } },
    [
      el("div", { class: "pf-table-detail" }, [
        grid,
        mounts ? el("p", { class: "pf-table-detail-label", text: "Mounts" }) : null,
        mounts,
        buildPortsBlock(entry),
        el("p", { class: "pf-table-detail-label", text: "Shell" }),
        shellHint,
        actions,
      ]),
    ],
  );
  return el("tr", { class: "pf-table-expand-row", dataset: { key: `expand:${instance.name}` } }, [cell]);
}

function actionButton(action, iconName, label, name, variant = "") {
  return el(
    "button",
    { class: `pf-button pf-m-secondary pf-m-small ${variant}`.trim(), type: "button", dataset: { action, name } },
    [icon(iconName), el("span", { text: label })],
  );
}

function buildGroupRow(key, group) {
  const counts = group ? group.counts : null;
  const parts = [];
  if (counts) {
    parts.push(`${counts.total} total`);
    if (counts.running || counts.stopped) parts.push(`${counts.running} running / ${counts.stopped} stopped`);
    if (counts.problems) parts.push(`${counts.problems} problem${counts.problems === 1 ? "" : "s"}`);
  }
  return el("tr", { class: "pf-table-group-row" }, [
    el("td", { class: "pf-table-group-cell", attrs: { colspan: String(TOTAL_COLUMNS) } }, [
      el("span", { class: "pf-table-group-icon" }, [icon("layers")]),
      el("span", { class: "pf-table-group-label", text: key }),
      el("span", { class: "pf-table-group-counts", text: parts.join(" · ") }),
    ]),
  ]);
}

/* -- table ---------------------------------------------------------------- */
export function createTable(handlers = {}) {
  const headCheck = el("input", {
    class: "head-check",
    type: "checkbox",
    attrs: { "aria-label": "Select all rows on this page" },
  });

  const headRow = el("tr", {}, [el("th", { class: "pf-table-toggle-cell", attrs: { scope: "col" } }, [el("span", { class: "visually-hidden", text: "Expand" })]), el("th", { class: "pf-table-check-cell", attrs: { scope: "col" } }, [headCheck])]);

  const headCells = new Map();
  for (const column of COLUMNS) {
    const indicator = icon("sort");
    const button = el(
      "button",
      { class: "pf-table-sort", type: "button", dataset: { sort: column.key } },
      [el("span", { text: column.label }), indicator],
    );
    const cell = el("th", { class: `pf-table-cell ${column.cls}`, attrs: { scope: "col", "aria-sort": "none" } }, [button]);
    headCells.set(column.key, { cell, button, indicator });
    headRow.append(cell);
  }
  headRow.append(el("th", { class: "pf-table-kebab-cell", attrs: { scope: "col" } }, [el("span", { class: "visually-hidden", text: "Actions" })]));

  const tbody = el("tbody");
  const table = el("table", { class: "pf-table" }, [
    el("caption", { class: "visually-hidden", text: "mvm instances" }),
    el("thead", {}, [headRow]),
    tbody,
  ]);
  const tableWrap = el("div", { class: "pf-table-wrap" }, [table]);

  const pagination = el("div", { class: "pf-pagination" });
  const root = el("section", { class: "pf-table-container", attrs: { "aria-label": "Instances" } }, [tableWrap, pagination]);

  const state = {
    lastSignature: "",
    rows: [],
    view: null,
    renderedRows: 0,
  };

  function signature(view) {
    const rows = view.rows;
    const start = (view.page - 1) * view.perPage;
    const pageRows = rows.slice(start, start + view.perPage);
    const names = pageRows.map((entry) => entry.instance.name);
    return [
      view.page,
      view.perPage,
      view.rows.length,
      view.sortKey,
      view.sortDir,
      view.groupBy,
      view.density,
      names.join(","),
      pageRows
        .map((entry) => `${entry.instance.name}:${entry.instance.state}:${entry.problem ? 1 : 0}:${entry.mounts.length}:${entry.instance.gpu_id || ""}`)
        .join("|"),
      Array.from(view.selected).sort().join(","),
      Array.from(view.expanded).sort().join(","),
      view.focusedKey || "",
    ].join(";");
  }

  function syncHead(view) {
    for (const [key, refs] of headCells) {
      const active = key === view.sortKey;
      refs.cell.setAttribute("aria-sort", active ? (view.sortDir < 0 ? "descending" : "ascending") : "none");
      refs.button.classList.toggle("pf-m-active", active);
      refs.indicator.dataset.dir = active ? (view.sortDir < 0 ? "desc" : "asc") : "none";
      refs.cell.dataset.sortKey = key;
    }
    const start = (view.page - 1) * view.perPage;
    const pageRows = view.rows.slice(start, start + view.perPage);
    const selectedOnPage = pageRows.filter((entry) => view.selected.has(entry.instance.name)).length;
    headCheck.checked = pageRows.length > 0 && selectedOnPage === pageRows.length;
    headCheck.indeterminate = selectedOnPage > 0 && selectedOnPage < pageRows.length;
    headCheck.setAttribute(
      "aria-label",
      pageRows.length ? `Select all ${pageRows.length} rows on this page` : "Select all rows on this page",
    );
  }

  function captureFocus() {
    const active = document.activeElement;
    if (!active || !root.contains(active)) return null;
    const row = active.closest("tr[data-key]");
    const name = row && row.dataset.key;
    const action = active.dataset ? active.dataset.action : null;
    const kind = active.dataset ? active.dataset.expand ? "expand" : active.dataset.kebab ? "kebab" : active.classList.contains("row-check") ? "check" : active.classList.contains("pf-table-name-button") ? "name" : active.classList.contains("pf-table-sort") ? "sort" : null : null;
    return { name, action, kind, sort: active.dataset ? active.dataset.sort : null };
  }

  function restoreFocus(info) {
    if (!info) return;
    if (info.kind === "sort" && info.sort) {
      const target = root.querySelector(`[data-sort="${info.sort}"]`);
      if (target) target.focus({ preventScroll: true });
      return;
    }
    if (!info.name) return;
    const row = tbody.querySelector(`tr[data-key="${CSS.escape(info.name)}"]`);
    if (!row) return;
    let target = null;
    if (info.kind === "expand") target = row.querySelector("[data-expand]");
    else if (info.kind === "kebab") target = row.querySelector("[data-kebab]");
    else if (info.kind === "check") target = row.querySelector(".row-check");
    else if (info.kind === "name") target = row.querySelector(".pf-table-name-button");
    else if (info.action) target = row.closest(".pf-table-expand-row") ? null : row.querySelector(`[data-action="${info.action}"]`);
    else target = row;
    if (target) target.focus({ preventScroll: true });
  }

  function renderPagination(view) {
    const total = view.rows.length;
    const pages = Math.max(1, Math.ceil(total / view.perPage));
    const page = Math.min(Math.max(1, view.page), pages);
    const start = total ? (page - 1) * view.perPage + 1 : 0;
    const end = Math.min(total, page * view.perPage);

    const control = (targetPage, label, iconName, disabled) =>
      el(
        "button",
        {
          class: "pf-pagination-button",
          type: "button",
          dataset: { page: String(targetPage) },
          attrs: { "aria-label": label, disabled: disabled ? "" : null },
        },
        [icon(iconName)],
      );

    const perPage = el("select", { class: "pf-select pf-pagination-select", attrs: { "aria-label": "Items per page" } }, PER_PAGE_OPTIONS.map((option) => el("option", { value: String(option), text: `${option} per page`, selected: option === view.perPage })));

    const numberButtons = pageList(page, pages).map((item) => {
      if (item === "gap") return el("span", { class: "pf-pagination-gap", text: "…" });
      return el(
        "button",
        {
          class: `pf-pagination-button pf-pagination-number${item === page ? " pf-m-current" : ""}`.trim(),
          type: "button",
          dataset: { page: String(item) },
          attrs: { "aria-label": `Go to page ${item}`, "aria-current": item === page ? "page" : null },
        },
        [el("span", { text: String(item) })],
      );
    });

    pagination.replaceChildren(
      el("p", { class: "pf-pagination-total", attrs: { role: "status", "aria-live": "polite" } }, [
        el("span", { text: total ? `${start} – ${end} of ${num(total)}` : "0 of 0" }),
      ]),
      el("div", { class: "pf-pagination-controls" }, [
        perPage,
        control(1, "Go to first page", "first", page <= 1),
        control(page - 1, "Go to previous page", "prev", page <= 1),
        ...numberButtons,
        control(page + 1, "Go to next page", "next", page >= pages),
        control(pages, "Go to last page", "last", page >= pages),
      ]),
    );
  }

  function renderRows(view) {
    const info = captureFocus();
    tbody.replaceChildren();
    const start = (view.page - 1) * view.perPage;
    const pageRows = view.rows.slice(start, start + view.perPage);
    const groups = new Map((view.model && view.model.groups ? view.model.groups : []).map((group) => [group.key, group]));
    let lastGroup = null;
    let rendered = 0;

    for (const entry of pageRows) {
      if (view.groupBy !== "none") {
        const key = view.groupKeyFor(entry.instance);
        if (key !== lastGroup) {
          tbody.append(buildGroupRow(key, groups.get(key)));
          lastGroup = key;
        }
      }
      const tr = buildRow();
      paintRow(tr, entry, view);
      tbody.append(tr);
      rendered += 1;
      if (view.expanded.has(entry.instance.name)) {
        tbody.append(buildDetailRow(entry, view));
        rendered += 1;
      }
    }
    state.renderedRows = rendered;
    restoreFocus(info);
  }

  /* -- events ------------------------------------------------------------- */
  root.addEventListener("click", (event) => {
    const check = event.target.closest("input.row-check, input.head-check");
    if (check) {
      event.preventDefault();
      if (check === headCheck) {
        if (handlers.onSelectPage) handlers.onSelectPage();
      } else {
        const row = check.closest("tr[data-key]");
        if (row && handlers.onToggleSelect) handlers.onToggleSelect(row.dataset.key, { shiftKey: event.shiftKey, checked: null });
      }
      return;
    }

    const expand = event.target.closest("[data-expand]");
    if (expand) {
      if (handlers.onExpand) handlers.onExpand(expand.dataset.expand);
      return;
    }

    const sort = event.target.closest("[data-sort]");
    if (sort) {
      if (handlers.onSort) handlers.onSort(sort.dataset.sort);
      return;
    }

    const kebab = event.target.closest("[data-kebab]");
    if (kebab) {
      if (handlers.onKebab) handlers.onKebab(kebab.dataset.kebab, kebab);
      return;
    }

    const action = event.target.closest("[data-action]");
    if (action) {
      if (handlers.onAction) handlers.onAction(action.dataset.action, action.dataset.name, action);
      return;
    }

    const pageButton = event.target.closest("[data-page]");
    if (pageButton) {
      if (handlers.onPage) handlers.onPage(Number(pageButton.dataset.page));
      return;
    }

    const row = event.target.closest("tr[data-key]");
    if (row && handlers.onRowClick) handlers.onRowClick(row.dataset.key, event);
  });

  root.addEventListener("change", (event) => {
    if (event.target.classList && event.target.classList.contains("pf-pagination-select")) {
      if (handlers.onPerPage) handlers.onPerPage(Number(event.target.value));
    }
  });

  root.addEventListener("dblclick", (event) => {
    if (event.target.closest("button, input, a")) return;
    const row = event.target.closest("tr[data-key]");
    if (row && handlers.onExpand) handlers.onExpand(row.dataset.key);
  });

  root.addEventListener("focusin", (event) => {
    const row = event.target.closest("tr[data-key]");
    if (row && handlers.onFocus) handlers.onFocus(row.dataset.key);
  });

  return {
    element: root,
    table,

    get renderedRows() {
      return state.renderedRows;
    },

    render(view) {
      state.view = view;
      const sig = signature(view);
      syncHead(view);
      renderPagination(view);
      if (sig !== state.lastSignature) {
        state.lastSignature = sig;
        renderRows(view);
      }
    },

    /** Force a rebuild on the next render (e.g. after async detail load). */
    invalidate() {
      state.lastSignature = "";
    },

    focusKey(name) {
      const row = tbody.querySelector(`tr[data-key="${CSS.escape(name)}"]`);
      if (!row) return;
      row.focus({ preventScroll: false });
      row.scrollIntoView({ block: "nearest" });
    },

    rowNames() {
      return Array.from(tbody.querySelectorAll("tr.pf-table-row")).map((row) => row.dataset.key);
    },

    scrollToTop() {
      tableWrap.scrollTop = 0;
    },

    openMenu,
  };
}

function setText(node, value) {
  if (!node) return;
  const next = String(value);
  if (node.textContent !== next) node.textContent = next;
}

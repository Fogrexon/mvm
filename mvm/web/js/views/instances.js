/*
 * Instances view at fleet scale, in the PatternFly admin-console idiom:
 * toolbar (search / state filter / group-by / density / bulk select) + a
 * sortable, paginated table with expandable detail rows and a row kebab.
 *
 * Only the current page of rows lives in the DOM, so hundreds of instances
 * render as fast as dozens. Selection is keyed by name and survives the 2.5 s
 * refresh; bulk lifecycle actions run sequentially with progress.
 */

import { state, refreshNow } from "../store.js";
import { el, icon, toast, emptyState, confirmDialog, withBusy, copyText, openModal, openMenu, setText } from "../ui.js";
import { num } from "../format.js";
import * as api from "../api.js";
import { isDemo, demoCount, exposeDemoControls, recordDemoMetrics } from "../demo.js";
import { buildModel, groupKeyFor, SORT_KEYS, GROUP_BYS } from "./instances/model.js";
import { createTable, PER_PAGE_OPTIONS } from "./instances/table.js";
import { executeBulk } from "./instances/bulk.js";

const SORT_KEY = "mvm.instances.sort";
const GROUP_KEY = "mvm.instances.group";
const PER_PAGE_KEY = "mvm.instances.perpage";
const DENSITY_KEY = "mvm.instances.density";

const DENSITIES = ["default", "compact"];

function readSetting(key, fallback, allowed) {
  try {
    const value = window.localStorage.getItem(key);
    if (value !== null && value !== undefined && (!allowed || allowed.includes(value))) return value;
  } catch (_error) {
    /* storage can be disabled; fall back to the default */
  }
  return fallback;
}

function writeSetting(key, value) {
  try {
    window.localStorage.setItem(key, value);
  } catch (_error) {
    /* ignore quota/private-mode failures */
  }
}

function isTypingTarget(node) {
  if (!node || typeof node.tagName !== "string") return false;
  return (
    node.tagName === "INPUT" ||
    node.tagName === "TEXTAREA" ||
    node.tagName === "SELECT" ||
    node.isContentEditable === true
  );
}

function describeResult(action, payload) {
  if (!payload) return null;
  if (action === "start" || action === "stop" || action === "restart") {
    const stateText = payload.state || payload.status;
    return stateText ? `state: ${stateText}` : null;
  }
  if (action === "destroy") return payload.container_present === false ? "container removed" : null;
  return payload.vmid ? `vmid ${payload.vmid}` : null;
}

export const instancesView = {
  mounted: false,
  query: "",
  stateFilter: "all",
  groupBy: "none",
  sortKey: "name",
  sortDir: 1,
  page: 1,
  perPage: 20,
  density: "default",
  selection: new Set(),
  expanded: new Set(),
  focusKey: null,
  anchorName: null,
  visibleNames: [],
  bulkRunning: false,
  model: null,
  orderedEntries: [],

  endpoints: [
    { name: "instances", maxAgeMs: 2500 },
    { name: "health", maxAgeMs: 5000 },
    { name: "volumes", maxAgeMs: 15000 },
    // Published ports are shown in each row's detail panel.
    { name: "ports", maxAgeMs: 8000 },
    { name: "gpus", maxAgeMs: 20000 },
    { name: "profiles", maxAgeMs: 30000 },
  ],

  /** Deep link support: `#/instances?q=<text>` pre-fills the search box. */
  applyQuery(params) {
    const wanted = (params.get("q") || "").trim();
    if (!wanted || wanted === this.query) return;
    this.query = wanted;
    if (this.searchInput) this.searchInput.value = wanted;
    this.page = 1;
    this.render();
  },

  /* -- mount -------------------------------------------------------------- */
  mount(root) {
    this.root = root;
    this.pane = root.querySelector('[data-slot="instances"]');
    this.searchInput = root.querySelector("#instance-search");
    this.stateFilterSelect = root.querySelector("#instance-filter");
    this.groupSelect = root.querySelector("#instance-group");
    this.countNode = root.querySelector('[data-slot="instance-count"]');
    this.summaryNode = root.querySelector('[data-slot="instance-summary"]');
    this.bannerSlot = root.querySelector('[data-slot="instance-banners"]');
    this.selectionBar = root.querySelector('[data-slot="selection-bar"]');
    this.chipsNode = root.querySelector('[data-slot="instance-chips"]');
    this.bulkButton = root.querySelector("#instance-bulk");
    this.densityButton = root.querySelector("#instance-density");
    this.helpButton = root.querySelector("#instance-help");

    const handlers = {
      onAction: (action, name, button) => this.onAction(action, name, button),
      onToggleSelect: (name, options) => this.onToggleSelect(name, options),
      onSelectPage: () => this.selectPage(),
      onSort: (key) => this.onSort(key),
      onExpand: (name) => this.toggleExpand(name),
      onRowClick: (name, event) => this.onRowClick(name, event),
      onKebab: (name, button) => this.openRowMenu(name, button),
      onPage: (page) => this.goToPage(page),
      onPerPage: (value) => this.setPerPage(value),
      onFocus: (name) => {
        this.focusKey = name;
      },
    };

    this.table = createTable(handlers);
    this.restoreSettings();
    this.pane.append(this.table.element);

    this.searchInput.addEventListener("input", () => {
      this.query = this.searchInput.value.trim();
      this.page = 1;
      this.scheduleRender();
    });

    this.stateFilterSelect.addEventListener("change", () => {
      this.stateFilter = this.stateFilterSelect.value || "all";
      this.page = 1;
      this.render();
    });

    this.groupSelect.addEventListener("change", () => {
      this.groupBy = GROUP_BYS.includes(this.groupSelect.value) ? this.groupSelect.value : "none";
      writeSetting(GROUP_KEY, this.groupBy);
      this.page = 1;
      this.render();
    });

    if (this.bulkButton) this.bulkButton.addEventListener("click", () => this.openBulkMenu());
    if (this.densityButton) {
      this.densityButton.addEventListener("click", () => {
        this.density = this.density === "compact" ? "default" : "compact";
        writeSetting(DENSITY_KEY, this.density);
        this.syncDensityButton();
        this.render();
      });
    }
    if (this.helpButton) this.helpButton.addEventListener("click", () => this.openShortcuts());

    this.selectionBar.addEventListener("click", (event) => {
      const button = event.target.closest("[data-bulk]");
      if (!button) return;
      const action = button.dataset.bulk;
      if (action === "clear") {
        this.clearSelection();
        return;
      }
      void this.runBulk(action);
    });

    if (this.chipsNode) {
      this.chipsNode.addEventListener("click", (event) => {
        const button = event.target.closest("[data-clear-filter]");
        if (!button) return;
        const filter = button.dataset.clearFilter;
        if (filter === "search") {
          this.query = "";
          if (this.searchInput) this.searchInput.value = "";
        } else if (filter === "state") {
          this.stateFilter = "all";
          if (this.stateFilterSelect) this.stateFilterSelect.value = "all";
        }
        this.page = 1;
        this.render();
      });
    }

    this.bannerSlot.addEventListener("click", (event) => {
      const button = event.target.closest("[data-banner-action]");
      if (!button) return;
      if (button.dataset.bannerAction === "retry") refreshNow();
      if (button.dataset.bannerAction === "exit-demo") this.exitDemo();
    });

    this.keydownHandler = (event) => this.onKeydown(event);
    document.addEventListener("keydown", this.keydownHandler);

    if (isDemo()) {
      exposeDemoControls({
        update: () => this.update(),
        perPage: () => this.perPage,
        renderedRows: () => this.table.renderedRows,
        page: () => this.page,
      });
    }

    this.syncFilterControls();
    this.syncDensityButton();
    this.render();
  },

  activate() {
    this.syncFilterControls();
    this.syncDensityButton();
  },

  update() {
    this.render();
  },

  /* -- settings ----------------------------------------------------------- */
  restoreSettings() {
    this.groupBy = readSetting(GROUP_KEY, "none", GROUP_BYS);
    const storedSort = readSetting(SORT_KEY, "name:1");
    const [key, direction] = String(storedSort).split(":");
    this.sortKey = SORT_KEYS.includes(key) ? key : "name";
    this.sortDir = direction === "-1" ? -1 : 1;
    this.perPage = Number(readSetting(PER_PAGE_KEY, "20"));
    if (!PER_PAGE_OPTIONS.includes(this.perPage)) this.perPage = 20;
    this.density = readSetting(DENSITY_KEY, "default", DENSITIES);
    if (this.groupSelect) this.groupSelect.value = this.groupBy;
  },

  syncFilterControls() {
    if (this.stateFilterSelect) this.stateFilterSelect.value = this.stateFilter;
  },

  syncDensityButton() {
    if (!this.densityButton) return;
    const compact = this.density === "compact";
    this.densityButton.setAttribute("aria-pressed", compact ? "true" : "false");
    this.densityButton.classList.toggle("pf-m-active", compact);
    this.densityButton.title = compact ? "Comfortable row spacing" : "Compact row spacing";
  },

  scheduleRender() {
    if (this.renderFrame) return;
    this.renderFrame = requestAnimationFrame(() => {
      this.renderFrame = 0;
      this.render();
    });
  },

  /* -- data --------------------------------------------------------------- */
  orderedRows(model) {
    if (this.groupBy === "none") return model.filtered;
    return model.groups.flatMap((group) => group.entries);
  },

  pageCount() {
    return Math.max(1, Math.ceil(this.orderedEntries.length / this.perPage));
  },

  clampPage() {
    this.page = Math.min(Math.max(1, this.page), this.pageCount());
    return this.page;
  },

  /* -- selection ---------------------------------------------------------- */
  pruneSelection(model) {
    if (!this.selection.size && !this.expanded.size) return;
    const names = new Set(model.entries.map((entry) => entry.instance.name));
    for (const name of Array.from(this.selection)) if (!names.has(name)) this.selection.delete(name);
    for (const name of Array.from(this.expanded)) if (!names.has(name)) this.expanded.delete(name);
    if (this.focusKey && !names.has(this.focusKey)) this.focusKey = null;
  },

  onToggleSelect(name, { shiftKey = false, checked = null } = {}) {
    if (!name) return;
    if (shiftKey && this.anchorName && this.anchorName !== name) {
      const names = this.visibleNames;
      const from = names.indexOf(this.anchorName);
      const to = names.indexOf(name);
      if (from >= 0 && to >= 0) {
        const select = checked === null ? !this.selection.has(name) : Boolean(checked);
        const [low, high] = from <= to ? [from, to] : [to, from];
        for (let index = low; index <= high; index += 1) {
          if (select) this.selection.add(names[index]);
          else this.selection.delete(names[index]);
        }
        this.focusKey = name;
        this.anchorName = name;
        this.render();
        return;
      }
    }
    const next = checked === null ? !this.selection.has(name) : Boolean(checked);
    if (next) this.selection.add(name);
    else this.selection.delete(name);
    this.focusKey = name;
    this.anchorName = name;
    this.render();
  },

  selectPage() {
    const names = this.visibleNames;
    if (!names.length) return;
    const allSelected = names.every((name) => this.selection.has(name));
    for (const name of names) {
      if (allSelected) this.selection.delete(name);
      else this.selection.add(name);
    }
    this.render();
  },

  selectAllFiltered() {
    const names = this.orderedEntries.map((entry) => entry.instance.name);
    if (!names.length) return;
    const allSelected = names.every((name) => this.selection.has(name));
    for (const name of names) {
      if (allSelected) this.selection.delete(name);
      else this.selection.add(name);
    }
    this.render();
  },

  clearSelection() {
    this.selection.clear();
    this.anchorName = null;
    this.render();
  },

  selectedNames() {
    const known = new Set(this.orderedEntries.map((entry) => entry.instance.name));
    const visible = this.visibleNames.filter((name) => this.selection.has(name));
    const rest = Array.from(this.selection).filter((name) => !this.visibleNames.includes(name) && known.has(name));
    return [...visible, ...rest.sort()];
  },

  openBulkMenu() {
    if (!this.bulkButton) return;
    const pageNames = this.visibleNames;
    const filteredNames = this.orderedEntries.map((entry) => entry.instance.name);
    openMenu(
      this.bulkButton,
      [
        {
          label: pageNames.length ? `Select all on this page (${pageNames.length})` : "Select all on this page",
          iconName: "check",
          disabled: !pageNames.length,
          onClick: () => this.selectPage(),
        },
        {
          label: filteredNames.length ? `Select all filtered (${num(filteredNames.length)})` : "Select all filtered",
          iconName: "layers",
          disabled: !filteredNames.length,
          onClick: () => this.selectAllFiltered(),
        },
        { separator: true },
        {
          label: "Select none",
          iconName: "close",
          disabled: !this.selection.size,
          onClick: () => this.clearSelection(),
        },
      ],
      { align: "end", label: "Bulk select" },
    );
  },

  /* -- row kebab ---------------------------------------------------------- */
  openRowMenu(name, anchor) {
    const entry = this.model && this.model.byName.get(name);
    if (!entry) return;
    const instance = entry.instance;
    const running = instance.state === "running";
    openMenu(
      anchor,
      [
        running
          ? { label: "Stop", iconName: "stop", onClick: () => void this.runPower(name, "stop", null) }
          : { label: "Start", iconName: "play", onClick: () => void this.runPower(name, "start", null) },
        running ? { label: "Restart", iconName: "restart", onClick: () => void this.runPower(name, "restart", null) } : null,
        { separator: true },
        { label: "Expand details", iconName: "chevron", onClick: () => this.toggleExpand(name) },
        {
          label: "Copy shell command",
          iconName: "copy",
          onClick: () =>
            copyText(`mvm enter ${name}`).then((ok) =>
              toast(ok ? "Copied shell command" : "Copy failed", { tone: ok ? "ok" : "warn", detail: `mvm enter ${name}` }),
            ),
        },
        { separator: true },
        { label: "Destroy", iconName: "trash", danger: true, onClick: () => void this.destroyOne(name, null) },
      ],
      { align: "end", label: `Actions for ${name}` },
    );
  },

  toggleExpand(name) {
    if (this.expanded.has(name)) this.expanded.delete(name);
    else this.expanded.add(name);
    this.focusKey = name;
    this.render();
  },

  goToPage(page) {
    if (!Number.isFinite(page)) return;
    const next = Math.min(Math.max(1, Math.round(page)), this.pageCount());
    if (next === this.page) return;
    this.page = next;
    this.focusKey = null;
    this.render();
    this.table.scrollToTop();
  },

  setPerPage(value) {
    if (!PER_PAGE_OPTIONS.includes(value)) return;
    this.perPage = value;
    writeSetting(PER_PAGE_KEY, String(value));
    this.page = 1;
    this.render();
  },

  onSort(key) {
    if (!SORT_KEYS.includes(key)) return;
    if (this.sortKey === key) this.sortDir = this.sortDir < 0 ? 1 : -1;
    else {
      this.sortKey = key;
      this.sortDir = 1;
    }
    writeSetting(SORT_KEY, `${this.sortKey}:${this.sortDir}`);
    this.page = 1;
    this.render();
  },

  /* -- rendering ---------------------------------------------------------- */
  render() {
    if (!this.pane) return;
    const started = performance.now();
    const model = buildModel({
      query: this.query,
      stateFilter: this.stateFilter,
      sortKey: this.sortKey,
      sortDir: this.sortDir,
      groupBy: this.groupBy,
    });
    this.model = model;
    this.pruneSelection(model);
    this.orderedEntries = this.orderedRows(model);
    this.clampPage();

    this.renderSummary(model);
    this.renderBanners(model);
    this.renderChips();

    const errorOnly = !state.instances && state.errors.instances;
    if (!model.entries.length) {
      if (errorOnly) this.showPaneState(this.buildErrorState());
      else if (!state.instances) this.showPaneState(this.buildLoadingState());
      else this.showPaneState(this.buildEmptyState());
      this.visibleNames = [];
      this.renderSelectionBar(model);
      this.measure(started, model, 0);
      return;
    }

    if (!this.orderedEntries.length) {
      this.showPaneState(this.buildFilteredEmptyState());
      this.visibleNames = [];
      this.renderSelectionBar(model);
      this.measure(started, model, 0);
      return;
    }

    if (this.pane.firstElementChild !== this.table.element) {
      this.pane.replaceChildren(this.table.element);
    }
    this.table.element.classList.toggle("pf-m-compact", this.density === "compact");

    const view = {
      rows: this.orderedEntries,
      model,
      page: this.page,
      perPage: this.perPage,
      selected: this.selection,
      expanded: this.expanded,
      focusedKey: this.focusKey,
      sortKey: this.sortKey,
      sortDir: this.sortDir,
      groupBy: this.groupBy,
      density: this.density,
      groupKeyFor: (instance) => groupKeyFor(instance, this.groupBy),
    };
    this.table.render(view);
    this.visibleNames = this.table.rowNames();
    this.renderSelectionBar(model);
    this.measure(started, model, this.table.renderedRows);
  },

  measure(started, model, renderedRows) {
    if (!isDemo()) return;
    recordDemoMetrics({
      updateMs: performance.now() - started,
      totalRows: model.counts.total,
      visibleRows: model.counts.visible,
      renderedRows,
      perPage: this.perPage,
      page: this.page,
    });
  },

  showPaneState(node) {
    this.pane.replaceChildren(node);
  },

  renderSummary(model) {
    const counts = model.counts;
    const parts = [`${counts.visible} / ${counts.total}`, `${counts.running} running`];
    if (counts.problems) parts.push(`${counts.problems} problem${counts.problems === 1 ? "" : "s"}`);
    setText(this.summaryNode, parts.join(" · "));
    if (this.summaryNode) {
      this.summaryNode.title = `${counts.visible} shown of ${counts.total} total · ${counts.running} running · ${counts.stopped} stopped`;
    }
    if (this.countNode) {
      setText(this.countNode, counts.total ? `${counts.visible} shown / ${counts.total} total / ${counts.running} running` : "");
    }
  },

  renderChips() {
    if (!this.chipsNode) return;
    const chips = [];
    if (this.stateFilter !== "all") {
      chips.push(
        el("span", { class: "pf-label pf-m-blue pf-chip" }, [
          el("span", { text: `State: ${this.stateFilter}` }),
          el(
            "button",
            { class: "pf-chip-close", type: "button", dataset: { clearFilter: "state" }, attrs: { "aria-label": "Clear state filter" } },
            [icon("close")],
          ),
        ]),
      );
    }
    if (this.query) {
      chips.push(
        el("span", { class: "pf-label pf-m-blue pf-chip" }, [
          el("span", { text: `Search: “${this.query}”` }),
          el(
            "button",
            { class: "pf-chip-close", type: "button", dataset: { clearFilter: "search" }, attrs: { "aria-label": "Clear search filter" } },
            [icon("close")],
          ),
        ]),
      );
    }
    this.chipsNode.replaceChildren(...chips);
    this.chipsNode.hidden = chips.length === 0;
  },

  /* -- banners ------------------------------------------------------------ */
  renderBanners(model) {
    const unreachable = (Array.isArray(state.providers) ? state.providers : []).filter(
      (provider) => provider.reachable === false,
    );
    const error = state.errors.instances || "";
    const signature = `${model.demo}|${demoCount()}|${error}|${unreachable.map((provider) => provider.name).join(",")}`;
    if (signature === this.bannerSignature) return;
    this.bannerSignature = signature;
    if (!this.bannerSlot) return;

    const banners = [];
    if (model.demo) {
      banners.push(
        el("div", { class: "pf-alert pf-m-info", attrs: { role: "status" } }, [
          el("span", { class: "pf-alert-icon" }, [icon("bolt")]),
          el("div", { class: "pf-alert-body" }, [
            el("p", { class: "pf-alert-title", text: "Demo mode" }),
            el("p", {
              class: "pf-alert-text",
              text: `${num(demoCount())} synthetic instances (demo-001…). No write endpoint is called; start / stop / restart / destroy are inert.`,
            }),
          ]),
          el(
            "button",
            { class: "pf-button pf-m-secondary pf-m-small", type: "button", dataset: { bannerAction: "exit-demo" } },
            [icon("close"), el("span", { text: "Exit demo" })],
          ),
        ]),
      );
    }
    if (error) {
      banners.push(
        el("div", { class: "pf-alert pf-m-warning", attrs: { role: "alert" } }, [
          el("span", { class: "pf-alert-icon" }, [icon("alert")]),
          el("div", { class: "pf-alert-body" }, [
            el("p", {
              class: "pf-alert-title",
              text: model.entries.length ? "Showing last known data" : "Instances unavailable",
            }),
            el("p", { class: "pf-alert-text", text: error }),
          ]),
          el(
            "button",
            { class: "pf-button pf-m-secondary pf-m-small", type: "button", dataset: { bannerAction: "retry" } },
            [icon("refresh"), el("span", { text: "Retry" })],
          ),
        ]),
      );
    }
    if (unreachable.length) {
      const names = unreachable.map((provider) => provider.name).join(", ");
      banners.push(
        el("div", { class: "pf-alert pf-m-warning", attrs: { role: "status" } }, [
          el("span", { class: "pf-alert-icon" }, [icon("alert")]),
          el("div", { class: "pf-alert-body" }, [
            el("p", {
              class: "pf-alert-title",
              text: unreachable.length === 1 ? "Provider unreachable" : `${unreachable.length} providers unreachable`,
            }),
            el("p", {
              class: "pf-alert-text",
              text: `${names} — rows from these providers may be stale. Filter by “Problems” to isolate them.`,
            }),
          ]),
        ]),
      );
    }
    this.bannerSlot.replaceChildren(...banners);
    this.bannerSlot.hidden = banners.length === 0;
  },

  /* -- empty / degraded states -------------------------------------------- */
  buildLoadingState() {
    return emptyState({
      iconName: "clock",
      title: "Loading instances…",
      text: "Waiting for the first response from mvm-api.",
    });
  },

  buildErrorState() {
    return emptyState({
      iconName: "alert",
      title: "Could not load instances",
      text: state.errors.instances || "The panel could not reach mvm-api.",
      action: el(
        "button",
        { class: "pf-button pf-m-primary", type: "button", on: { click: () => refreshNow() } },
        [icon("refresh"), el("span", { text: "Retry now" })],
      ),
    });
  },

  buildEmptyState() {
    return emptyState({
      iconName: "layers",
      title: "No instances yet",
      text: "Instances are disposable LXC containers managed by mvm. Create one from a profile and destroy it whenever you are done.",
      action: el("a", { class: "pf-button pf-m-primary", href: "#/create" }, [
        icon("plus"),
        el("span", { text: "Create the first instance" }),
      ]),
    });
  },

  buildFilteredEmptyState() {
    const parts = [];
    if (this.query) parts.push(`query “${this.query}”`);
    if (this.stateFilter !== "all") parts.push(`state filter “${this.stateFilter}”`);
    return emptyState({
      iconName: "search",
      title: "No instances match",
      text: parts.length ? `Nothing matches ${parts.join(" + ")}.` : "Adjust the filter or the search query.",
      action: el(
        "button",
        {
          class: "pf-button pf-m-secondary",
          type: "button",
          on: {
            click: () => {
              this.query = "";
              if (this.searchInput) this.searchInput.value = "";
              this.stateFilter = "all";
              this.syncFilterControls();
              this.page = 1;
              this.render();
            },
          },
        },
        [icon("close"), el("span", { text: "Clear filters" })],
      ),
    });
  },

  /* -- selection toolbar -------------------------------------------------- */
  renderSelectionBar(model) {
    if (!this.selectionBar) return;
    const selected = this.selectedNames();
    const hidden = selected.filter((name) => !this.visibleNames.includes(name)).length;
    const total = model && model.counts ? model.counts.total : 0;
    const signature = [selected.length, hidden, this.bulkRunning, total].join("|");
    const visible = selected.length > 0;
    this.selectionBar.hidden = !visible;
    if (signature === this.selectionSig) return;
    this.selectionSig = signature;
    if (!visible) {
      this.selectionBar.replaceChildren();
      return;
    }

    const label =
      selected.length === 1
        ? "1 instance selected"
        : `${num(selected.length)} instances selected${hidden ? ` · ${num(hidden)} on other pages` : ""}`;

    const bulkButton = (action, iconName, text, variant = "") =>
      el(
        "button",
        {
          class: `pf-button ${variant}`.trim(),
          type: "button",
          dataset: { bulk: action },
          attrs: { disabled: this.bulkRunning ? "" : null },
        },
        [icon(iconName), el("span", { text })],
      );

    this.selectionBar.replaceChildren(
      el("p", { class: "pf-selection-count", attrs: { role: "status", "aria-live": "polite" } }, [
        el("span", { text: label }),
      ]),
      el("div", { class: "pf-selection-actions" }, [
        bulkButton("start", "play", "Start"),
        bulkButton("stop", "stop", "Stop"),
        bulkButton("restart", "restart", "Restart"),
        bulkButton("destroy", "trash", "Destroy", "pf-m-danger"),
        el(
          "button",
          { class: "pf-button pf-m-link", type: "button", dataset: { bulk: "clear" } },
          [el("span", { text: "Clear selection" })],
        ),
      ]),
    );
  },

  /* -- row actions -------------------------------------------------------- */
  onAction(action, name, button) {
    if (!name) return;
    if (action === "shell") {
      copyText(`mvm enter ${name}`).then((ok) =>
        toast(ok ? "Copied shell command" : "Copy failed", { tone: ok ? "ok" : "warn", detail: `mvm enter ${name}` }),
      );
      return;
    }
    if (action === "start" || action === "stop" || action === "restart") {
      void this.runPower(name, action, button);
      return;
    }
    if (action === "destroy") void this.destroyOne(name, button);
  },

  demoWriteToast() {
    toast("Demo mode — writes are disabled", {
      tone: "warn",
      detail: "The synthetic instance set is read-only by design.",
    });
  },

  async runPower(name, action, button) {
    if (isDemo()) {
      this.demoWriteToast();
      return;
    }
    await withBusy(button, async () => {
      try {
        const payload = await api.post(`instances/${encodeURIComponent(name)}/${action}`, {}, { timeout: 180000 });
        toast(`${action} ${name}`, { tone: "ok", detail: describeResult(action, payload) });
        refreshNow();
      } catch (error) {
        toast(`Could not ${action} ${name}`, { tone: "error", detail: error.message });
      }
    });
  },

  async destroyOne(name, button) {
    if (isDemo()) {
      this.demoWriteToast();
      return;
    }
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
  },

  async runBulk(action) {
    if (this.bulkRunning) return;
    const names = this.selectedNames();
    if (!names.length) return;
    this.bulkRunning = true;
    this.selectionSig = "";
    this.renderSelectionBar(this.model || { counts: { total: 0 } });
    try {
      const result = await executeBulk(action, names);
      if (result.cancelled) return;
      const keep = new Set([...(result.failedNames || [])]);
      if (result.skipped) for (const name of names) if (!keep.has(name)) keep.add(name);
      this.selection = keep;
      this.anchorName = null;
      refreshNow();
    } finally {
      this.bulkRunning = false;
      this.selectionSig = "";
      this.render();
    }
  },

  /* -- shortcuts ---------------------------------------------------------- */
  openShortcuts() {
    const shortcuts = [
      ["/", "Focus the search field"],
      ["j / ↓", "Focus the next row on this page"],
      ["k / ↑", "Focus the previous row on this page"],
      ["space", "Toggle selection of the focused row"],
      ["enter", "Expand / collapse the focused row"],
      ["esc", "Clear selection, then filters"],
      ["shift+click", "Select a range of rows"],
      ["?", "Show this help"],
    ];
    openModal({
      title: "Keyboard shortcuts",
      subtitle: "Instances view",
      size: "sm",
      content: el(
        "dl",
        { class: "pf-detail-grid shortcut-grid" },
        shortcuts.flatMap(([key, description]) => [
          el("dt", {}, [el("kbd", { class: "pf-kbd", text: key })]),
          el("dd", { text: description }),
        ]),
      ),
      actions: [],
    });
  },

  /* -- keyboard ----------------------------------------------------------- */
  onKeydown(event) {
    if (!this.root || this.root.hidden) return;
    const modalRoot = document.getElementById("modal-root");
    if (modalRoot && modalRoot.childElementCount > 0) return;
    if (document.querySelector(".pf-menu")) return;
    const target = event.target;
    const typing = isTypingTarget(target);

    if (event.key === "Escape") {
      if (typing && target.value) {
        target.value = "";
        if (target === this.searchInput) {
          this.query = "";
          this.render();
        }
        event.preventDefault();
        return;
      }
      if (typing) {
        target.blur();
        return;
      }
      if (this.selection.size) {
        event.preventDefault();
        this.clearSelection();
        return;
      }
      if (this.query || this.stateFilter !== "all") {
        event.preventDefault();
        this.query = "";
        if (this.searchInput) this.searchInput.value = "";
        this.stateFilter = "all";
        this.syncFilterControls();
        this.page = 1;
        this.render();
      }
      return;
    }

    if (typing) return;
    if (event.metaKey || event.ctrlKey || event.altKey) return;

    if (event.key === "/") {
      event.preventDefault();
      if (this.searchInput) {
        this.searchInput.focus();
        this.searchInput.select();
      }
      return;
    }
    if (event.key === "?") {
      event.preventDefault();
      this.openShortcuts();
      return;
    }
    if (event.key === "j" || event.key === "ArrowDown") {
      event.preventDefault();
      this.moveFocus(1);
      return;
    }
    if (event.key === "k" || event.key === "ArrowUp") {
      event.preventDefault();
      this.moveFocus(-1);
      return;
    }
    if (event.key === " " || event.code === "Space") {
      if (!this.focusKey) return;
      event.preventDefault();
      this.onToggleSelect(this.focusKey, {});
      return;
    }
    if (event.key === "Enter") {
      if (!this.focusKey) return;
      event.preventDefault();
      this.toggleExpand(this.focusKey);
    }
  },

  moveFocus(delta) {
    const names = this.visibleNames;
    if (!names.length) return;
    const current = names.indexOf(this.focusKey);
    let next;
    if (current < 0) next = delta > 0 ? 0 : names.length - 1;
    else next = Math.min(names.length - 1, Math.max(0, current + delta));
    this.setFocus(names[next]);
  },

  setFocus(name) {
    if (!name) return;
    this.focusKey = name;
    if (!this.anchorName) this.anchorName = name;
    this.render();
    this.table.focusKey(name);
  },

  onRowClick(name, event) {
    if (event && event.shiftKey) {
      this.onToggleSelect(name, { shiftKey: true, checked: null });
      return;
    }
    this.anchorName = name;
    this.setFocus(name);
  },

  exitDemo() {
    try {
      const url = new URL(window.location.href);
      url.searchParams.delete("demo");
      if (url.hash.includes("?")) {
        const [path, query] = url.hash.split("?");
        const params = new URLSearchParams(query);
        params.delete("demo");
        const rest = params.toString();
        url.hash = rest ? `${path}?${rest}` : path;
      }
      window.location.assign(url.toString());
    } catch (_error) {
      window.location.assign(window.location.pathname);
    }
  },
};

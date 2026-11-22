/*
 * DOM helpers, notifications and modal plumbing.
 *
 * No inline event handlers are used anywhere in the panel: every control is
 * wired with addEventListener (mostly by delegation from a container).
 */

const SVG_NS = "http://www.w3.org/2000/svg";
let modalSequence = 0;

/* -- elements ------------------------------------------------------------- */
export function el(tag, props = {}, children = []) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(props || {})) {
    if (value === null || value === undefined || value === false) continue;
    if (key === "class") node.className = value;
    else if (key === "text") node.textContent = String(value);
    else if (key === "dataset") Object.assign(node.dataset, value);
    else if (key === "attrs") {
      for (const [name, val] of Object.entries(value)) {
        if (val === null || val === undefined || val === false) continue;
        node.setAttribute(name, val === true ? "" : String(val));
      }
    } else if (key === "on") {
      for (const [event, handler] of Object.entries(value)) {
        node.addEventListener(event, handler);
      }
    } else if (key === "style") {
      Object.assign(node.style, value);
    } else {
      node[key] = value;
    }
  }
  for (const child of [].concat(children)) {
    if (child === null || child === undefined || child === false) continue;
    node.append(child instanceof Node ? child : document.createTextNode(String(child)));
  }
  return node;
}

export function svgEl(tag, attrs = {}, children = []) {
  const node = document.createElementNS(SVG_NS, tag);
  for (const [name, value] of Object.entries(attrs || {})) {
    if (value === null || value === undefined || value === false) continue;
    node.setAttribute(name, String(value));
  }
  for (const child of [].concat(children)) {
    if (child) node.append(child);
  }
  return node;
}

export function icon(name, className = "") {
  const svg = svgEl("svg", { class: className ? `icon ${className}` : "icon" });
  const use = svgEl("use", { href: `#i-${name}` });
  svg.append(use);
  svg.setAttribute("aria-hidden", "true");
  svg.setAttribute("focusable", "false");
  return svg;
}

export function clear(node) {
  while (node && node.firstChild) node.removeChild(node.firstChild);
}

export function setText(node, value) {
  if (!node) return;
  const next = String(value);
  if (node.textContent !== next) node.textContent = next;
}

export function emptyState({ iconName = "empty", title, text, action = null }) {
  return el("div", { class: "empty" }, [
    el("span", { class: "empty-icon" }, [icon(iconName)]),
    el("p", { class: "empty-title", text: title }),
    text ? el("p", { class: "empty-text", text }) : null,
    action || null,
  ]);
}

/**
 * Keyed reconciliation for a list container. Reuses existing nodes (matching
 * `data-key`) so a 2.5s poll never blows away focus, scroll or CSS transitions.
 */
export function reconcile(container, items, { key, create, update }) {
  const existing = new Map();
  for (const child of Array.from(container.children)) {
    const childKey = child.dataset ? child.dataset.key : undefined;
    if (childKey !== undefined) existing.set(childKey, child);
    else child.remove();
  }
  const seen = new Set();
  const ordered = [];
  for (const item of items) {
    const id = String(key(item));
    seen.add(id);
    let node = existing.get(id);
    if (!node) {
      node = create(item);
      node.dataset.key = id;
    }
    if (update) update(node, item);
    ordered.push(node);
  }
  for (const [id, node] of existing) {
    if (!seen.has(id)) node.remove();
  }
  ordered.forEach((node, index) => {
    const current = container.children[index];
    if (current !== node) container.insertBefore(node, current || null);
  });
  return ordered;
}

/* -- buttons -------------------------------------------------------------- */
export function button({
  label,
  iconName = null,
  variant = "",
  size = "",
  className = "",
  type = "button",
  title = null,
  ariaLabel = null,
  onClick = null,
}) {
  const classes = ["btn", variant, size, className].filter(Boolean).join(" ");
  const node = el(
    "button",
    {
      class: classes,
      type,
      title: title || undefined,
      attrs: ariaLabel ? { "aria-label": ariaLabel } : null,
      on: onClick ? { click: onClick } : null,
    },
    [iconName ? icon(iconName) : null, label ? el("span", { text: label }) : null],
  );
  return node;
}

export function iconButton({ iconName, label, onClick = null, className = "", title = null }) {
  return el("button", {
    class: `icon-btn ${className}`.trim(),
    type: "button",
    attrs: { "aria-label": label, title: title || label },
    on: onClick ? { click: onClick } : null,
  }, [icon(iconName)]);
}

/** Disable a button and spin its icon while `work()` is in flight. */
export async function withBusy(node, work) {
  if (!node) return work();
  if (node.classList.contains("is-busy")) return undefined;
  node.classList.add("is-busy");
  node.disabled = true;
  try {
    return await work();
  } finally {
    node.classList.remove("is-busy");
    node.disabled = false;
  }
}

/* -- toasts --------------------------------------------------------------- */
const TOAST_TONES = { ok: "check", info: "info", warn: "alert", error: "alert" };

export function toast(title, { detail = null, tone = "info", timeout = 5200 } = {}) {
  const root = document.getElementById("toasts");
  if (!root) return { dismiss() {} };

  while (root.children.length >= 5) root.firstElementChild.remove();

  let timer = 0;
  const closeButton = el(
    "button",
    { class: "toast-close", type: "button", attrs: { "aria-label": "Dismiss notification" } },
    [icon("close")],
  );
  const node = el("div", { class: "toast", dataset: { tone } }, [
    el("span", { class: "toast-icon" }, [icon(TOAST_TONES[tone] || "info")]),
    el("div", { class: "toast-body" }, [
      el("p", { class: "toast-title", text: title }),
      detail ? el("p", { class: "toast-detail", text: detail }) : null,
    ]),
    closeButton,
  ]);

  const dismiss = () => {
    if (!node.isConnected) return;
    clearTimeout(timer);
    node.classList.add("is-leaving");
    node.addEventListener("animationend", () => node.remove(), { once: true });
    setTimeout(() => node.remove(), 400);
  };

  closeButton.addEventListener("click", dismiss);
  root.append(node);
  if (timeout > 0) timer = setTimeout(dismiss, timeout);
  return { dismiss };
}

/* -- clipboard ------------------------------------------------------------ */
export async function copyText(text) {
  try {
    if (navigator.clipboard && window.isSecureContext) {
      await navigator.clipboard.writeText(text);
      return true;
    }
  } catch (_error) {
    /* the clipboard API is unavailable: use execCommand below */
  }
  const area = el("textarea", { class: "visually-hidden" });
  area.value = text;
  document.body.append(area);
  area.select();
  let ok = false;
  try {
    ok = document.execCommand("copy");
  } catch (_error) {
    ok = false;
  } finally {
    area.remove();
  }
  return ok;
}

/* -- modals --------------------------------------------------------------- */
const FOCUSABLE =
  'a[href], button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])';

export function openModal({ title, subtitle = null, size = "", content, actions = [], onClose = null }) {
  const root = document.getElementById("modal-root");
  const previousFocus = document.activeElement;
  const titleId = `modal-title-${++modalSequence}`;
  const bodyId = `${titleId}-body`;

  const closeButton = iconButton({
    iconName: "close",
    label: "Close dialog",
    onClick: () => close(),
  });

  const footer = actions.length
    ? el(
        "footer",
        { class: "modal-actions" },
        actions.map((action) =>
          button({
            label: action.label,
            iconName: action.iconName || null,
            variant: action.variant || "",
            onClick: action.onClick ? (event) => action.onClick(event, { close }) : undefined,
            type: action.submit ? "submit" : "button",
            className: action.className || "",
          }),
        ),
      )
    : null;

  const card = el(
    "div",
    {
      class: "modal",
      dataset: size ? { size } : {},
      attrs: {
        role: "dialog",
        "aria-modal": "true",
        "aria-labelledby": titleId,
        "aria-describedby": subtitle ? bodyId : null,
      },
    },
    [
      el("header", { class: "modal-head" }, [
        el("div", {}, [
          el("h2", { class: "modal-title", id: titleId, text: title }),
          subtitle ? el("p", { class: "modal-sub", id: bodyId, text: subtitle }) : null,
        ]),
        closeButton,
      ]),
      el("div", { class: "modal-body" }, content),
      footer,
    ],
  );

  const backdrop = el("div", { class: "modal-backdrop" }, [card]);
  root.append(backdrop);
  document.body.style.overflow = "hidden";

  let closed = false;
  function close() {
    if (closed) return;
    closed = true;
    document.removeEventListener("keydown", onKeydown, true);
    document.body.style.overflow = "";
    backdrop.remove();
    if (previousFocus && typeof previousFocus.focus === "function") {
      previousFocus.focus({ preventScroll: true });
    }
    if (onClose) onClose();
  }

  function onKeydown(event) {
    if (event.key === "Escape") {
      event.preventDefault();
      close();
      return;
    }
    if (event.key !== "Tab") return;
    const focusables = Array.from(card.querySelectorAll(FOCUSABLE)).filter(
      (node) => node.offsetParent !== null || node === document.activeElement,
    );
    if (!focusables.length) return;
    const first = focusables[0];
    const last = focusables[focusables.length - 1];
    if (event.shiftKey && document.activeElement === first) {
      event.preventDefault();
      last.focus();
    } else if (!event.shiftKey && document.activeElement === last) {
      event.preventDefault();
      first.focus();
    }
  }

  backdrop.addEventListener("click", (event) => {
    if (event.target === backdrop) close();
  });
  document.addEventListener("keydown", onKeydown, true);

  // Focus the first meaningful control, never the close button.
  const preferred = card.querySelector(".modal-body input, .modal-body select, .modal-body textarea");
  (preferred || closeButton).focus({ preventScroll: true });

  return { close, card, backdrop };
}

/**
 * Confirmation dialog. When `requireText` is set the confirm button stays
 * disabled until the user types that exact string (used for destroy).
 */
export function confirmDialog({
  title,
  description = null,
  confirmLabel = "Confirm",
  cancelLabel = "Cancel",
  danger = false,
  requireText = null,
  note = null,
}) {
  return new Promise((resolve) => {
    let settled = false;
    const finish = (value) => {
      if (settled) return;
      settled = true;
      resolve(value);
    };

    const feedback = el("p", { class: "field-error", attrs: { role: "alert" } });
    feedback.hidden = true;

    let input = null;
    if (requireText) {
      input = el("input", {
        class: "input",
        type: "text",
        autocomplete: "off",
        spellcheck: false,
        attrs: { "aria-label": `Type ${requireText} to confirm` },
      });
    }

    const confirmButton = button({
      label: confirmLabel,
      variant: danger ? "btn-danger" : "btn-primary",
      onClick: () => {
        if (requireText && input.value.trim() !== requireText) return;
        finish(true);
        modal.close();
      },
    });
    if (requireText) confirmButton.disabled = true;

    const modal = openModal({
      title,
      size: "sm",
      content: [
        description ? el("p", { class: "modal-sub", text: description }) : null,
        note
          ? el("div", { class: "modal-note" }, [icon("alert"), el("span", { text: note })])
          : null,
        requireText
          ? el("label", { class: "field" }, [
              el("span", { class: "field-label" }, [
                el("span", { text: `Type ${requireText} to confirm` }),
              ]),
              input,
            ])
          : null,
        feedback,
      ],
      actions: [
        { label: cancelLabel, onClick: () => modal.close() },
        { label: confirmLabel, variant: danger ? "btn-danger" : "btn-primary", onClick: () => {}, className: "js-confirm" },
      ],
      onClose: () => finish(false),
    });

    // Replace the placeholder action with the real one (openModal already built
    // the footer), keeping markup/labels identical.
    const placeholder = modal.card.querySelector(".js-confirm");
    if (placeholder) {
      placeholder.replaceWith(confirmButton);
    }

    if (input) {
      input.addEventListener("input", () => {
        confirmButton.disabled = input.value.trim() !== requireText;
        feedback.hidden = true;
      });
      input.addEventListener("keydown", (event) => {
        if (event.key === "Enter" && !confirmButton.disabled) {
          event.preventDefault();
          confirmButton.click();
        }
      });
      setTimeout(() => input.focus(), 30);
    }
  });
}

/**
 * Modal wrapping a `<form>`: validates via the caller's `onSubmit`, shows
 * errors inline, closes on success.
 */
export function openFormModal({
  title,
  subtitle = null,
  fields = [],
  submitLabel = "Save",
  cancelLabel = "Cancel",
  note = null,
  onSubmit,
  size = "",
}) {
  const errorLine = el("p", { class: "field-error", attrs: { role: "alert" } });
  errorLine.hidden = true;

  const form = el("form", { class: "stack", novalidate: true }, fields);
  const modal = openModal({
    title,
    subtitle,
    size,
    content: [
      note
        ? el("div", { class: "modal-note" }, [icon("alert"), el("span", { text: note })])
        : null,
      form,
      errorLine,
    ],
    actions: [
      { label: cancelLabel, onClick: () => modal.close() },
      {
        label: submitLabel,
        variant: "btn-primary",
        submit: true,
        onClick: (event) => {
          event.preventDefault();
          form.requestSubmit();
        },
      },
    ],
  });

  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    errorLine.hidden = true;
    const submit = modal.card.querySelector(".modal-actions .btn-primary");
    if (submit && submit.classList.contains("is-busy")) return;
    try {
      if (submit) {
        submit.classList.add("is-busy");
        submit.disabled = true;
      }
      await onSubmit(form);
      modal.close();
    } catch (error) {
      errorLine.textContent = error && error.message ? error.message : String(error);
      errorLine.hidden = false;
    } finally {
      if (submit) {
        submit.classList.remove("is-busy");
        submit.disabled = false;
      }
    }
  });

  return { modal, form };
}

/** Read a form control's trimmed value. */
export function fieldValue(form, name) {
  const control = form.elements.namedItem(name);
  if (!control) return "";
  return String(control.value ?? "").trim();
}

/* -- menu ---------------------------------------------------------------- */
/*
 * Lightweight PatternFly-style dropdown menu used by the bulk selector and the
 * row kebab. One menu is open at a time; it closes on outside click, Escape,
 * scroll or resize and returns focus to its trigger.
 */
let openMenuState = null;

export function closeMenu() {
  if (!openMenuState) return;
  const current = openMenuState;
  openMenuState = null;
  document.removeEventListener("pointerdown", current.onPointerDown, true);
  document.removeEventListener("keydown", current.onKeydown, true);
  window.removeEventListener("resize", current.close, true);
  window.removeEventListener("scroll", current.close, true);
  current.menu.remove();
  current.anchor.setAttribute("aria-expanded", "false");
  if (current.anchor.isConnected) current.anchor.focus({ preventScroll: true });
  if (current.onClose) current.onClose();
}

/**
 * Open a dropdown menu anchored to `anchor`.
 * `items` entries: { label, iconName, danger, disabled, onClick } or
 * { separator: true }.
 */
export function openMenu(anchor, items, { align = "start", label = null } = {}) {
  if (!anchor) return null;
  closeMenu();

  const menu = el("div", {
    class: "pf-menu",
    attrs: { role: "menu", ...(label ? { "aria-label": label } : {}) },
  });

  for (const item of items || []) {
    if (!item) continue;
    if (item.separator) {
      menu.append(el("div", { class: "pf-menu-sep", attrs: { role: "separator" } }));
      continue;
    }
    const button = el(
      "button",
      {
        class: `pf-menu-item${item.danger ? " pf-m-danger" : ""}`,
        type: "button",
        attrs: { role: "menuitem", disabled: item.disabled ? "" : null },
      },
      [item.iconName ? icon(item.iconName) : el("span", { class: "pf-menu-spacer", attrs: { "aria-hidden": "true" } }), el("span", { text: item.label })],
    );
    button.addEventListener("click", (event) => {
      event.preventDefault();
      event.stopPropagation();
      closeMenu();
      if (item.onClick) item.onClick();
    });
    menu.append(button);
  }

  document.body.append(menu);
  anchor.setAttribute("aria-expanded", "true");
  anchor.setAttribute("aria-haspopup", "menu");

  const rect = anchor.getBoundingClientRect();
  const menuRect = menu.getBoundingClientRect();
  let left = align === "end" ? rect.right - menuRect.width : rect.left;
  left = Math.max(8, Math.min(window.innerWidth - menuRect.width - 8, left));
  let top = rect.bottom + 4;
  if (top + menuRect.height > window.innerHeight - 8) {
    top = Math.max(8, rect.top - menuRect.height - 4);
  }
  menu.style.left = `${left}px`;
  menu.style.top = `${top}px`;
  menu.style.minWidth = `${Math.max(180, rect.width)}px`;

  const close = () => closeMenu();
  const onPointerDown = (event) => {
    if (menu.contains(event.target) || anchor.contains(event.target)) return;
    closeMenu();
  };
  const onKeydown = (event) => {
    if (event.key === "Escape") {
      event.preventDefault();
      event.stopPropagation();
      closeMenu();
      return;
    }
    if (event.key !== "ArrowDown" && event.key !== "ArrowUp" && event.key !== "Home" && event.key !== "End") return;
    const focusable = Array.from(menu.querySelectorAll(".pf-menu-item:not([disabled])"));
    if (!focusable.length) return;
    event.preventDefault();
    const index = focusable.indexOf(document.activeElement);
    let next = index;
    if (event.key === "ArrowDown") next = index < 0 ? 0 : (index + 1) % focusable.length;
    else if (event.key === "ArrowUp") next = index <= 0 ? focusable.length - 1 : index - 1;
    else if (event.key === "Home") next = 0;
    else next = focusable.length - 1;
    focusable[next].focus({ preventScroll: true });
  };

  document.addEventListener("pointerdown", onPointerDown, true);
  document.addEventListener("keydown", onKeydown, true);
  window.addEventListener("resize", close, true);
  window.addEventListener("scroll", close, true);

  openMenuState = { anchor, menu, close, onPointerDown, onKeydown, onClose: null };

  const first = menu.querySelector(".pf-menu-item:not([disabled])");
  if (first) first.focus({ preventScroll: true });
  return { close: closeMenu, menu };
}

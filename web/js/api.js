/*
 * Thin client for the panel's same-origin proxy.
 *
 * Every request is relative to the document's base URL (`<base>/api/...`), so
 * the panel works at any mount point. The browser never sees the API bearer
 * token: mvm/panel.py injects it server-side on the way to mvm-api.
 */

const API_ROOT = new URL("api/", document.baseURI);

export class ApiError extends Error {
  constructor(message, { status = 0, detail = null } = {}) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.detail = detail;
  }
}

function timeoutSignal(ms) {
  if (typeof AbortSignal !== "undefined" && typeof AbortSignal.timeout === "function") {
    return AbortSignal.timeout(ms);
  }
  const controller = new AbortController();
  setTimeout(() => controller.abort(), ms);
  return controller.signal;
}

async function request(path, { method = "GET", body = null, timeout = 120000 } = {}) {
  const url = new URL(String(path).replace(/^\/+/, ""), API_ROOT);
  const init = {
    method,
    cache: "no-store",
    credentials: "same-origin",
    headers: { Accept: "application/json" },
    signal: timeoutSignal(timeout),
  };
  if (body !== null && body !== undefined) {
    init.headers["Content-Type"] = "application/json";
    init.body = JSON.stringify(body);
  }

  let response;
  try {
    response = await fetch(url, init);
  } catch (error) {
    throw new ApiError("Panel server is unreachable", {
      detail: error && error.name === "TimeoutError" ? "request timed out" : String(error),
    });
  }

  const text = await response.text();
  let payload = null;
  if (text) {
    try {
      payload = JSON.parse(text);
    } catch (_error) {
      payload = null;
    }
  }

  if (!response.ok) {
    const message =
      (payload && (payload.error || payload.message)) || `mvm API returned ${response.status}`;
    throw new ApiError(message, {
      status: response.status,
      detail: payload && payload.detail ? payload.detail : null,
    });
  }
  return payload;
}

export function get(path, options) {
  return request(path, { ...options, method: "GET" });
}

export function post(path, body, options) {
  return request(path, { ...options, method: "POST", body: body ?? {} });
}

export function del(path, options) {
  return request(path, { ...options, method: "DELETE" });
}

export { API_ROOT };

/**
 * `GET /v1/providers` is being added by a parallel change. If it is not there
 * yet (404) — or a proxy/older API answers oddly — degrade to a single local
 * pseudo-provider so the chrome still renders without error noise.
 */
export async function loadProviders() {
  try {
    const payload = await get("providers", { timeout: 15000 });
    const list = Array.isArray(payload)
      ? payload
      : payload && Array.isArray(payload.providers)
        ? payload.providers
        : null;
    if (list && list.length) {
      return list.map((entry) => ({
        name: String(entry && entry.name ? entry.name : "local"),
        kind: String(entry && entry.kind ? entry.kind : "local"),
        reachable: entry && entry.reachable !== false,
        version: entry && entry.version ? String(entry.version) : null,
        nodes: Number.isFinite(Number(entry && entry.nodes)) ? Number(entry.nodes) : null,
        guests: Number.isFinite(Number(entry && entry.guests)) ? Number(entry.guests) : null,
        url: entry && entry.url ? String(entry.url) : null,
        error: entry && entry.error ? String(entry.error) : null,
        synthetic: false,
      }));
    }
  } catch (_error) {
    /* expected until the providers endpoint lands; fall through */
  }
  return [
    {
      name: "local",
      kind: "local",
      reachable: true,
      version: null,
      nodes: null,
      guests: null,
      url: null,
      error: null,
      synthetic: true,
    },
  ];
}

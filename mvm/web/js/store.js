/*
 * Shared state. Views read from here; the app shell writes after each poll.
 * A tiny registration hook lets views request an out-of-band refresh without
 * importing the app module (which would create a cycle).
 */

export const state = {
  health: null,
  nodes: null,
  cpu: null,
  // The CPU view asks for the server's rolling series once, then keeps its own
  // copy and polls the newest sample only.
  cpuWantHistory: true,
  gpus: null,
  guests: null,
  instances: null,
  volumes: null,
  operations: null,
  profiles: null,
  providers: [],
  errors: {},
  lastSync: 0,
};

let refreshHandler = () => {};

export function setRefreshHandler(handler) {
  refreshHandler = handler;
}

export function refreshNow() {
  try {
    refreshHandler();
  } catch (error) {
    console.error("refresh failed", error);
  }
}

export function markError(key, message) {
  if (!message) {
    delete state.errors[key];
    return;
  }
  state.errors[key] = message;
}

export function clearError(key) {
  delete state.errors[key];
}

export function errorCount() {
  return Object.keys(state.errors).length;
}

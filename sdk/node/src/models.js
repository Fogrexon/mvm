/** Plain objects with an `extra` bag holding unknown API fields. */

export const FIELDS = {
  health: ['status', 'service', 'version', 'local_node', 'nodes', 'mode', 'time', 'db', 'pve'],
  instance: ['name', 'vmid', 'node', 'profile', 'state', 'gpu', 'created'],
  exec: ['stdout', 'stderr', 'returncode', 'success', 'vmid', 'node', 'argv', 'kind', 'name'],
  volume: ['name', 'path', 'host_path', 'instances'],
  token: ['id', 'instance', 'actions', 'targets', 'expires_at', 'note'],
  exposure: ['name', 'instance', 'guest_port', 'listen_port', 'address', 'listening'],
  operation: ['id', 'time', 'action', 'target', 'status', 'detail'],
  template: ['name', 'path', 'size_bytes'],
};

/** SDK field <- API field, where the names differ (filled when absent). */
export const ALIASES = {
  instance: { gpu: 'gpu_id', created: 'created_at' },
  volume: { host_path: 'path', instances: 'attached_to' },
  exposure: { address: 'listen_address' },
  operation: { time: 'ts', status: 'result' },
};

const aliasesFor = (known) =>
  Object.values(FIELDS).includes(known)
    ? ALIASES[Object.keys(FIELDS).find((key) => FIELDS[key] === known)] ?? {}
    : {};

export function fromDict(data, known = []) {
  const allowed = new Set(known);
  const out = {};
  const extra = {};
  for (const [key, value] of Object.entries(data ?? {})) {
    if (allowed.has(key)) out[key] = value;
    else extra[key] = value;
  }
  for (const [name, apiKey] of Object.entries(aliasesFor(known)))
    if ((out[name] === undefined || out[name] === null) && data && apiKey in data)
      out[name] = data[apiKey];
  for (const key of known) if (!(key in out)) out[key] = null;
  // Unknown fields stay on the object as well as in `extra`, so an API
  // addition is visible immediately and never breaks parsing.
  return { ...extra, ...out, extra };
}

export function execResult(data) {
  const result = fromDict(data, FIELDS.exec);
  Object.defineProperties(result, {
    stdoutBytes: {
      enumerable: false,
      get() {
        if (typeof this.extra?.stdout_b64 === 'string')
          return Buffer.from(this.extra.stdout_b64, 'base64');
        return Buffer.from(this.stdout ?? '', 'utf8');
      },
    },
    stderrBytes: {
      enumerable: false,
      get() {
        if (typeof this.extra?.stderr_b64 === 'string')
          return Buffer.from(this.extra.stderr_b64, 'base64');
        return Buffer.from(this.stderr ?? '', 'utf8');
      },
    },
  });
  return result;
}

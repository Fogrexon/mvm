import { Resource, seg } from './base.js';
import { fromDict, execResult, FIELDS } from '../models.js';

const instance = (data) => fromDict(data, FIELDS.instance);

export class InstancesResource extends Resource {
  async list() {
    const payload = await this.client.request('GET', '/v1/instances');
    return payload.instances.map(instance);
  }

  /**
   * The API answers `{ instance: {...}, state, live, config, gpu_lease, ... }`;
   * the row is flattened so `.name` / `.vmid` work and the rest is kept.
   */
  async get(name) {
    let payload = await this.client.request('GET', `/v1/instances/${seg(name)}`);
    if (payload && typeof payload.instance === 'object' && payload.instance !== null) {
      const { instance: row, ...rest } = payload;
      payload = { ...row, ...rest };
    }
    return instance(payload);
  }

  async create(name, profile = 'lightweight', options = {}) {
    const body = { name, profile };
    for (const key of ['template', 'gpu', 'gpu_mode', 'gpu_mem', 'ip', 'onboot', 'tags',
      'cores', 'memory', 'start', 'dry_run']) {
      if (options[key] !== undefined && options[key] !== null) body[key] = options[key];
    }
    if (options.volumes !== undefined) {
      body.volumes = options.volumes.map((item) =>
        typeof item === 'string' ? item
          : (item.name && item.path ? { name: item.name, mount_path: item.path } : item));
    }
    // No size_hint: removed from the API in 0.8.0.
    return instance(await this.client.request('POST', '/v1/instances', { body }));
  }

  start(name, options = {}) { return this._power(name, 'start', options); }
  stop(name, options = {}) { return this._power(name, 'stop', options); }
  // Not idempotent: retrying after a timeout would reboot the guest again.
  restart(name, options = {}) { return this._power(name, 'restart', options, false); }

  _power(name, action, options, idempotent = true) {
    return this.client.request('POST', `/v1/instances/${seg(name)}/${action}`,
      { idempotent, retry: options.retry });
  }

  async exec(name, command, options = {}) {
    const body = { command: Array.from(command, String), timeout: options.timeout ?? 120 };
    if (options.stdin !== undefined && options.stdin !== null)
      body.stdin_b64 = Buffer.from(options.stdin).toString('base64');
    if (options.stdinB64) body.stdin_b64 = options.stdinB64;
    const generic = Boolean(options.generic);
    const path = generic ? '/v1/exec' : `/v1/instances/${seg(name)}/exec`;
    if (generic) body.guest = name;
    return execResult(await this.client.request('POST', path, {
      body, retry: options.retry ?? false,
      timeout: options.client_timeout ?? options.clientTimeout,
    }));
  }

  logs(name, options = {}) {
    return this.client.request('POST', '/v1/logs',
      { body: { guest: name, lines: options.lines ?? 100 } });
  }

  destroy(name, options = {}) {
    return this.client.request('DELETE', `/v1/instances/${seg(name)}`,
      { params: { force: String(Boolean(options.force)),
        dry_run: String(Boolean(options.dryRun ?? options.dry_run)) } });
  }

  agent(name) { return this.client.request('POST', `/v1/instances/${seg(name)}/agent`); }

  gpu_mode(name, mode) {
    return this.client.request('POST', `/v1/instances/${seg(name)}/gpu-mode`,
      { body: { mode } });
  }

  gpu_mem(name, mem) {
    return this.client.request('POST', `/v1/instances/${seg(name)}/gpu-mem`,
      { body: { mem } });
  }

  /** Attach a GPU to a stopped instance (refused while it runs). */
  gpu_attach(name, gpu, options = {}) {
    const body = {};
    if (gpu) body.gpu = gpu;
    if (options.mode) body.mode = options.mode;
    if (options.mem !== undefined && options.mem !== null && options.mem !== '') {
      body.mem = options.mem;
    }
    return this.client.request('POST', `/v1/instances/${seg(name)}/gpu`, { body });
  }

  /** Detach the GPU from a stopped instance (refused while it runs). */
  gpu_detach(name) {
    return this.client.request('DELETE', `/v1/instances/${seg(name)}/gpu`);
  }
}

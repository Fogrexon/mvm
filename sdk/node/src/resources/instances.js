import { Resource } from './base.js';
import { fromDict, execResult, FIELDS } from '../models.js';

const instance = (data) => fromDict(data, FIELDS.instance);

export class InstancesResource extends Resource {
  async list(options = {}) {
    const payload = await this.client.request('GET', '/v1/instances',
      { params: options.provider ? { provider: options.provider } : undefined });
    return payload.instances.map(instance);
  }

  async get(name) {
    return instance(await this.client.request('GET', `/v1/instances/${name}`));
  }

  async create(name, profile = 'lightweight', options = {}) {
    const body = { name, profile };
    for (const key of ['template', 'gpu', 'gpu_mode', 'ip', 'onboot', 'tags',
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
  restart(name, options = {}) { return this._power(name, 'restart', options); }

  _power(name, action, options) {
    return this.client.request('POST', `/v1/instances/${name}/${action}`,
      { idempotent: true, retry: options.retry });
  }

  async exec(name, command, options = {}) {
    const body = { command: Array.from(command, String), timeout: options.timeout ?? 120 };
    if (options.stdin !== undefined && options.stdin !== null)
      body.stdin_b64 = Buffer.from(options.stdin).toString('base64');
    if (options.stdinB64) body.stdin_b64 = options.stdinB64;
    const generic = Boolean(options.generic);
    const path = generic ? '/v1/exec' : `/v1/instances/${name}/exec`;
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
    return this.client.request('DELETE', `/v1/instances/${name}`,
      { params: { force: String(Boolean(options.force)),
        dry_run: String(Boolean(options.dryRun ?? options.dry_run)) } });
  }

  agent(name) { return this.client.request('POST', `/v1/instances/${name}/agent`); }

  gpu_mode(name, mode) {
    return this.client.request('POST', `/v1/instances/${name}/gpu-mode`,
      { body: { mode } });
  }
}

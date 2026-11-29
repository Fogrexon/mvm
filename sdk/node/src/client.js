/** Transport, authentication, retry and the public client surface. */

import http from 'node:http';
import { MvmError, MvmTransportError, MvmVersionError } from './errors.js';
import { fromDict, FIELDS } from './models.js';
import {
  CpuResource, ExposesResource, GpusResource, GuestsResource, HealthResource,
  InstancesResource, IpPoolResource, NamesResource, NodesResource,
  OperationsResource, ProfilesResource, ProvidersResource, SessionsResource,
  TokensResource, UpdateResource, VolumesResource,
} from './resources/index.js';

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

function versionTuple(value) {
  if (!value) return [];
  return (String(value).split('-')[0].match(/\d+/g) ?? []).slice(0, 3).map(Number);
}

function socketRequest(socketPath, method, fullPath, raw, headers, timeoutMs) {
  return new Promise((resolve, reject) => {
    const req = http.request({
      socketPath, path: fullPath, method, headers,
      timeout: timeoutMs,
    }, (res) => {
      const chunks = [];
      res.on('data', (chunk) => chunks.push(chunk));
      res.on('end', () => resolve({
        status: res.statusCode ?? 0,
        data: Buffer.concat(chunks).toString('utf8'),
      }));
      res.on('error', reject);
    });
    req.on('timeout', () => req.destroy(new Error('socket request timed out')));
    req.on('error', reject);
    if (raw !== null) req.write(raw);
    req.end();
  });
}

export class MvmClient {
  constructor(options = {}) {
    const baseUrl = options.base_url ?? options.baseUrl ?? null;
    const minApiVersion = options.min_api_version ?? options.minApiVersion ?? null;
    const { token = null, socket = null, provider = null,
      timeout = 30, check = true, retry = null, retries = 3 } = options;
    const modes = [Boolean(baseUrl), Boolean(socket), Boolean(provider)];
    if (modes.filter(Boolean).length !== 1)
      throw new Error('pass exactly one of base_url, socket or provider');
    this.baseUrl = baseUrl ? baseUrl.replace(/\/+$/, '') : null;
    this.token = token;
    this.socketPath = socket;
    this.provider = provider;
    this.timeout = Number(timeout);
    this.retryDefault = retry;
    this.retries = Math.max(1, Number(retries));
    this.apiVersion = null;

    const healthResource = new HealthResource(this);
    this.health = Object.assign(() => healthResource.call(), healthResource);
    this.instances = new InstancesResource(this);
    this.volumes = new VolumesResource(this);
    this.nodes = new NodesResource(this);
    this.gpus = new GpusResource(this);
    this.cpu = new CpuResource(this);
    this.profiles = new ProfilesResource(this);
    this.tokens = new TokensResource(this);
    this.exposes = new ExposesResource(this);
    this.names = new NamesResource(this);
    this.sessions = new SessionsResource(this);
    this.operations = new OperationsResource(this);
    this.update = new UpdateResource(this);
    this.providers = new ProvidersResource(this);
    this.ip_pool = new IpPoolResource(this);
    this.ipPool = this.ip_pool; // camelCase alias
    this.guests = new GuestsResource(this);

    // A JS constructor cannot await, so the one health call is started here
    // and every regular request waits for it.  `await client.ready` exposes
    // the result and surfaces a version mismatch.
    this.ready = check ? this._checkVersion(minApiVersion) : Promise.resolve();
    this.ready.catch(() => {}); // avoid an unhandled rejection when unused
  }

  async _checkVersion(minApiVersion) {
    const info = fromDict(await this.request('GET', '/v1/health',
      { retry: false, internal: true }));
    this.apiVersion = info.version;
    const required = versionTuple(minApiVersion);
    if (required.length) {
      const actual = versionTuple(info.version);
      const older = required.some((part, index) => (actual[index] ?? -1) < part);
      if (older)
        throw new MvmVersionError(
          `mvm API ${info.version} is older than required ${minApiVersion}`,
          { required: minApiVersion, actual: info.version });
    }
    return info;
  }

  whoami() { return this.request('GET', '/v1/auth/whoami'); }

  exec(guest, command, options = {}) {
    return this.instances.exec(guest, command, { ...options, generic: true });
  }

  logs(guest, options = {}) {
    return this.request('POST', '/v1/logs',
      { body: { guest, lines: options.lines ?? 100 } });
  }

  reconcile(options = {}) {
    return this.request('POST', '/v1/reconcile', {
      body: { fix: Boolean(options.fix), include_remote: Boolean(options.includeRemote) },
    });
  }

  prune(body = {}) { return this.request('POST', '/v1/prune', { body }); }

  async request(method, path, {
    body = undefined, params = undefined, timeout = undefined,
    idempotent = false, retry = undefined, internal = false,
  } = {}) {
    if (!internal) await this.ready;
    let doRetry = retry === undefined ? this.retryDefault : retry;
    if (doRetry === null || doRetry === undefined)
      doRetry = idempotent || method === 'GET';
    const attempts = doRetry ? this.retries : 1;
    let actualMethod = method;
    let actualPath = path;
    let actualBody = body;
    let forwarded = false;
    if (this.provider) {
      const query = params ? '?' + new URLSearchParams(params).toString() : '';
      actualBody = { method, path: path + query, body: body ?? {} };
      actualPath = `/v1/providers/${encodeURIComponent(this.provider)}/forward`;
      actualMethod = 'POST';
      params = undefined;
      forwarded = true;
    }
    const query = params ? '?' + new URLSearchParams(params).toString() : '';
    const fullPath = actualPath + query;
    const raw = actualBody === undefined ? null : JSON.stringify(actualBody);
    const headers = { Accept: 'application/json' };
    if (raw !== null) headers['Content-Type'] = 'application/json';
    if (this.token && !this.socketPath) headers.Authorization = `Bearer ${this.token}`;
    const timeoutMs = (timeout ?? this.timeout) * 1000;

    for (let attempt = 0; attempt < attempts; attempt += 1) {
      let response;
      try {
        response = this.socketPath
          ? await socketRequest(this.socketPath, actualMethod, fullPath,
              raw === null ? null : Buffer.from(raw), {
                ...headers, 'Content-Length': Buffer.byteLength(raw ?? ''),
              }, timeoutMs)
          : await this._fetch(actualMethod, fullPath, raw, headers, timeoutMs);
      } catch (exc) {
        if (exc instanceof MvmError && exc.status < 500) throw exc;
        if (attempt + 1 >= attempts) {
          if (exc instanceof MvmError) throw exc;
          throw new MvmTransportError(String(exc?.message ?? exc), {
            cause: exc, method: actualMethod, path: fullPath,
          });
        }
        await sleep(100 * 2 ** attempt);
        continue;
      }
      let payload;
      try {
        payload = response.data ? JSON.parse(response.data) : {};
      } catch (exc) {
        throw new MvmError(0, 'invalid_json', `invalid JSON response: ${exc}`,
          { raw: response.data.slice(0, 512) });
      }
      if (response.status >= 400)
        throw MvmError.fromResponse(response.status, payload, actualMethod, actualPath);
      if (forwarded) {
        if (!payload || typeof payload !== 'object' || !('payload' in payload))
          throw new MvmError(200, 'bad_forward',
            'provider forward response has no payload', payload);
        return payload.payload;
      }
      return payload;
    }
    throw new Error('unreachable');
  }

  async _fetch(method, fullPath, raw, headers, timeoutMs) {
    const url = this.baseUrl + fullPath;
    try {
      const response = await fetch(url, {
        method, headers, body: raw ?? undefined,
        signal: AbortSignal.timeout(timeoutMs),
      });
      return { status: response.status, data: await response.text() };
    } catch (exc) {
      throw new MvmTransportError(`${method} ${url}: ${exc?.message ?? exc}`, {
        cause: exc, method, path: fullPath,
      });
    }
  }
}

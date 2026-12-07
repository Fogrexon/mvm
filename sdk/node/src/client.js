/** Transport, authentication, retry and the public client surface. */

import http from 'node:http';
import { MvmError, MvmTransportError, MvmVersionError, MvmUnsupportedError } from './errors.js';
import { fromDict, FIELDS } from './models.js';
import {
  ExposesResource, GpusResource, HealthResource,
  InstancesResource, IpPoolResource, NamesResource, NodesResource,
  OperationsResource, OperatorsResource, ProfilesResource, TemplatesResource,
  TokensResource, VolumesResource,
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
    const { token = null, socket = null,
      timeout = 30, check = true, retry = null, retries = 3 } = options;
    const modes = [Boolean(baseUrl), Boolean(socket)];
    if (modes.filter(Boolean).length !== 1)
      throw new Error('pass exactly one of base_url or socket');
    this.baseUrl = baseUrl ? baseUrl.replace(/\/+$/, '') : null;
    this.token = token;
    this.socketPath = socket;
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
    this.profiles = new ProfilesResource(this);
    this.tokens = new TokensResource(this);
    this.exposes = new ExposesResource(this);
    this.names = new NamesResource(this);
    this.operations = new OperationsResource(this);
    this.ip_pool = new IpPoolResource(this);
    this.ipPool = this.ip_pool; // camelCase alias
    this.operators = new OperatorsResource(this);
    this.templates = new TemplatesResource(this);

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
      // Lexicographic, like Python's tuple comparison: 3.1.0 >= 0.9.0 even
      // though 1 < 9 in the second place.
      let older = false;
      for (let index = 0; index < required.length; index += 1) {
        const have = actual[index] ?? -1;
        if (have !== required[index]) { older = have < required[index]; break; }
      }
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

  /**
   * The interactive console is served only on the unix socket, which needs the
   * caller's terminal and passed file descriptors; a plain HTTP client cannot
   * use it.  Fail loudly instead of sending POST /v1/console over the wire.
   */
  console() {
    throw new MvmUnsupportedError(
      'the interactive console needs the local unix socket and a terminal;'
      + ' use POST /v1/exec (client.exec) for non-interactive commands');
  }

  reconcile(options = {}) {
    return this.request('POST', '/v1/reconcile', {
      body: { fix: Boolean(options.fix), prune: Boolean(options.prune) },
    });
  }

  async request(method, path, {
    body = undefined, params = undefined, timeout = undefined,
    idempotent = false, retry = undefined, internal = false,
  } = {}) {
    if (!internal) await this.ready;
    let doRetry = retry === undefined ? this.retryDefault : retry;
    if (doRetry === null || doRetry === undefined)
      doRetry = idempotent || method === 'GET';
    const attempts = doRetry ? this.retries : 1;
    const actualMethod = method;
    const actualPath = path;
    const actualBody = body;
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
        if (exc instanceof MvmError && !(exc instanceof MvmTransportError)) throw exc;
        if (attempt + 1 >= attempts) {
          if (exc instanceof MvmError) throw exc;
          throw new MvmTransportError(String(exc?.message ?? exc), {
            cause: exc, method: actualMethod, path: fullPath,
          });
        }
        await sleep(100 * 2 ** attempt);
        continue;
      }
      if (response.status >= 500 && attempt + 1 < attempts) {
        // A retryable request (GET, start/stop, or retry: true) may meet a
        // transient server error, e.g. a busy database.
        await sleep(100 * 2 ** attempt);
        continue;
      }
      let payload;
      try {
        payload = response.data ? JSON.parse(response.data) : {};
      } catch (exc) {
        // A failing status from a proxy may not be JSON; keep the HTTP status
        // instead of reporting a local parse failure.
        if (response.status >= 400)
          throw MvmError.fromResponse(response.status, response.data.slice(0, 512),
            actualMethod, actualPath);
        throw new MvmError(0, 'invalid_json', `invalid JSON response: ${exc}`,
          { raw: response.data.slice(0, 512) });
      }
      if (response.status >= 400)
        throw MvmError.fromResponse(response.status, payload, actualMethod, actualPath);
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

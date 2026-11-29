import { Resource } from './base.js';

export class NodesResource extends Resource {
  list() { return this.client.request('GET', '/v1/nodes'); }
}

export class GuestsResource extends Resource {
  list() { return this.client.request('GET', '/v1/guests'); }
}

export class IpPoolResource extends Resource {
  report() { return this.client.request('GET', '/v1/ip-pool'); }
}

export class ProvidersResource extends Resource {
  list() { return this.client.request('GET', '/v1/providers'); }
}

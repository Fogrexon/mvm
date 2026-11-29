import { Resource } from './base.js';

export class NamesResource extends Resource {
  list() { return this.client.request('GET', '/v1/names'); }

  sync(name = null) {
    return this.client.request('POST', '/v1/names/sync',
      { body: name ? { name } : {} });
  }
}

import { Resource } from './base.js';

export class GpusResource extends Resource {
  list() { return this.client.request('GET', '/v1/gpus'); }
}

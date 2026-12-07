import { Resource } from './base.js';

export class GpusResource extends Resource {
  list(options = {}) {
    return this.client.request('GET', '/v1/gpus',
      options.usage === false ? { params: { usage: '0' } } : {});
  }
}

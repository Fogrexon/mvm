import { Resource } from './base.js';

export class CpuResource extends Resource {
  sample(node = null, options = {}) {
    const params = { history: options.history === false ? '0' : '1' };
    if (node) params.node = node;
    return this.client.request('GET', '/v1/cpu', { params });
  }
}

import { Resource } from './base.js';
import { fromDict, FIELDS } from '../models.js';

export class UpdateResource extends Resource {
  async check() {
    return fromDict(await this.client.request('GET', '/v1/update'), FIELDS.update);
  }

  apply(options = {}) {
    return this.client.request('POST', '/v1/update',
      { body: { no_restart: Boolean(options.no_restart ?? options.noRestart) } });
  }
}

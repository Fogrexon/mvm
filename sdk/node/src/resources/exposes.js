import { Resource } from './base.js';
import { fromDict, FIELDS } from '../models.js';

export class ExposesResource extends Resource {
  async list() {
    const payload = await this.client.request('GET', '/v1/exposures');
    return payload.exposures.map((row) => fromDict(row, FIELDS.exposure));
  }

  async create(name, instance, port, options = {}) {
    const body = { name, instance, guest_port: Number(port) };
    if (options.listen_port !== undefined) body.listen_port = Number(options.listen_port);
    return fromDict(await this.client.request('POST', '/v1/exposures', { body }),
      FIELDS.exposure);
  }

  remove(name) { return this.client.request('DELETE', `/v1/exposures/${name}`); }
}

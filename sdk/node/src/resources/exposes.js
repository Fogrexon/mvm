import { Resource, seg } from './base.js';
import { fromDict, FIELDS } from '../models.js';

export class ExposesResource extends Resource {
  async list() {
    const payload = await this.client.request('GET', '/v1/exposures');
    return payload.exposures.map((row) => fromDict(row, FIELDS.exposure));
  }

  /**
   * Publish `instance:port` on the host address `bind`.
   *
   * `bind` is required: '127.0.0.1' keeps the listener on the host, any other
   * host address publishes it there. '0.0.0.0' is refused.
   */
  async create(name, instance, port, bind, options = {}) {
    const body = { name, instance, guest_port: Number(port), bind };
    const listenPort = options.listen_port ?? options.listenPort;
    if (listenPort !== undefined && listenPort !== null) body.listen_port = Number(listenPort);
    return fromDict(await this.client.request('POST', '/v1/exposures', { body }),
      FIELDS.exposure);
  }

  remove(name) { return this.client.request('DELETE', `/v1/exposures/${seg(name)}`); }
}

import { Resource, seg } from './base.js';

/** The local operator allow-list (unix socket, or an admin token over HTTP). */
export class OperatorsResource extends Resource {
  list() { return this.client.request('GET', '/v1/operators'); }

  add(user) {
    return this.client.request('POST', '/v1/operators', { body: { user } });
  }

  remove(user) {
    return this.client.request('DELETE', `/v1/operators/${seg(user)}`);
  }
}

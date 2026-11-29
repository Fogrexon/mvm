import { Resource } from './base.js';

export class ProfilesResource extends Resource {
  list() { return this.client.request('GET', '/v1/profiles'); }
}

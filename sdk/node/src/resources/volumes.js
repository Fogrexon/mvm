import { Resource, seg } from './base.js';
import { fromDict, FIELDS } from '../models.js';

const volume = (data) => fromDict(data, FIELDS.volume);

export class VolumesResource extends Resource {
  async list() {
    const payload = await this.client.request('GET', '/v1/volumes');
    return payload.volumes.map(volume);
  }

  async get(name) {
    return volume(await this.client.request('GET', `/v1/volumes/${seg(name)}`));
  }

  async create(name) {
    return volume(await this.client.request('POST', '/v1/volumes', { body: { name } }));
  }

  async adopt(source, options = {}) {
    const body = { source };
    if (options.name) body.name = options.name;
    return volume(await this.client.request('POST', '/v1/volumes/adopt', { body }));
  }

  remove(name, options = {}) {
    return this.client.request('DELETE', `/v1/volumes/${seg(name)}`, {
      params: {
        force: String(Boolean(options.force)),
        keep_directory: String(Boolean(options.keep_directory ?? options.keepDirectory)),
      },
    });
  }

  attach(name, instance, path = '/workspace', options = {}) {
    return this.client.request('POST', `/v1/volumes/${seg(name)}/attach`, {
      body: { instance, mount_path: path, shared: Boolean(options.shared),
        no_restart: Boolean(options.no_restart ?? options.noRestart) },
    });
  }

  detach(name, instance = null, options = {}) {
    const body = { no_restart: Boolean(options.no_restart ?? options.noRestart) };
    if (instance) body.instance = instance;
    return this.client.request('POST', `/v1/volumes/${seg(name)}/detach`, { body });
  }
}

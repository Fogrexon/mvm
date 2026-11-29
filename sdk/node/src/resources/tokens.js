import { Resource } from './base.js';
import { fromDict, FIELDS } from '../models.js';

export class TokensResource extends Resource {
  async list() {
    const payload = await this.client.request('GET', '/v1/tokens');
    return payload.tokens.map((row) => fromDict(row, FIELDS.token));
  }

  issue(options = {}) {
    const body = { instance: options.instance, max_children: options.max_children ?? 0 };
    for (const key of ['actions', 'ttl', 'targets', 'exec_targets',
      'spawn_profiles', 'spawn_gpu', 'spawn_volumes', 'spawn_templates', 'note', 'install']) {
      if (options[key] !== undefined && options[key] !== null) body[key] = options[key];
    }
    return this.client.request('POST', '/v1/tokens', { body });
  }

  revoke(tokenId) {
    return this.client.request('DELETE', `/v1/tokens/${Number(tokenId)}`);
  }
}

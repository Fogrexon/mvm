import { Resource } from './base.js';
import { fromDict, FIELDS } from '../models.js';

const templateModel = (data) => fromDict(data, FIELDS.template);

export class TemplatesResource extends Resource {
  async list() {
    const payload = await this.client.request('GET', '/v1/templates');
    return payload.templates.map(templateModel);
  }

  async build(template, name = null) {
    return templateModel(await this.client.request('POST', '/v1/templates/build', {
      body: {
        name: name ?? `mvm-${template}.tar.zst`,
        source: { kind: 'builtin', template },
      },
      // A bake runs Provisioner work; the CLI allows an hour for it.
      timeout: 3600,
    }));
  }
}

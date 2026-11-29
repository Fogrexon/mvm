import { Resource } from './base.js';
import { fromDict, FIELDS } from '../models.js';

export class HealthResource extends Resource {
  async call() {
    return fromDict(await this.client.request('GET', '/v1/health'), FIELDS.health);
  }
}

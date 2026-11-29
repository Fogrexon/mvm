import { Resource } from './base.js';
import { fromDict, FIELDS } from '../models.js';

export class OperationsResource extends Resource {
  async list(limit = 20) {
    const payload = await this.client.request('GET', '/v1/operations',
      { params: { limit } });
    return payload.operations.map((row) => fromDict(row, FIELDS.operation));
  }
}

import { Resource } from './base.js';
import { MvmUnsupportedError } from '../errors.js';

const REASON = 'sessions need the local operator socket; use socket mode with a terminal, or exec() for non-interactive commands';

const denied = () => { throw new MvmUnsupportedError(REASON, 'operator-socket'); };

export class SessionsResource extends Resource {
  list() { return denied(); }
  create() { return denied(); }
  delete() { return denied(); }
  attach() { return denied(); }
}

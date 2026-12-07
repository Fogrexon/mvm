/**
 * One URL path segment.  `?`, `#` and `/` in a name are encoded, so e.g.
 * `destroy('pod?force=true#', { dryRun: true })` cannot become a real, forced
 * destroy.
 */
export const seg = (value) => encodeURIComponent(String(value));

export class Resource {
  constructor(client) { this.client = client; }
}

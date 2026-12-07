// Node SDK behaviour the shared conformance cases do not cover:
// version comparison, 5xx retry, restart retry policy and field aliases.
//
//   node sdk/node/test/unit.mjs
import http from 'node:http';
import assert from 'node:assert/strict';
import { MvmClient } from '../src/index.js';
import { fromDict, FIELDS } from '../src/models.js';

let checks = 0;
const ok = (what) => { checks += 1; console.log(`ok   ${what}`); };

// Path segments and retry policy (no network).
const offline = new MvmClient({ base_url: 'http://x.invalid', check: false });
const calls = [];
offline.request = async (method, path, options) => { calls.push([method, path, options]); return {}; };
await offline.instances.destroy('pod?force=true#', { dryRun: true });
assert.equal(calls[0][1], '/v1/instances/pod%3Fforce%3Dtrue%23');
assert.equal(calls[0][2].params.dry_run, 'true');
ok('a name is one encoded path segment');
await offline.instances.restart('p');
await offline.instances.start('p');
assert.equal(calls[1][2].idempotent, false);
assert.equal(calls[2][2].idempotent, true);
ok('restart is not retried by default, start is');
await offline.reconcile({ fix: true, prune: true });
assert.deepEqual(calls[3][2].body, { fix: true, prune: true });
ok('reconcile carries the prune flag');

assert.equal(fromDict({ gpu_id: 'g', created_at: 't' }, FIELDS.instance).gpu, 'g');
assert.equal(fromDict({ ts: 't', result: 'ok' }, FIELDS.operation).status, 'ok');
assert.equal(fromDict({ listen_address: 'a' }, FIELDS.exposure).address, 'a');
ok('model fields follow the API names');

// Version check and 5xx retry against a local server.
let hits = 0;
const server = http.createServer((req, res) => {
  if (req.url === '/v1/health') { res.end('{"version":"3.1.0"}'); return; }
  hits += 1;
  res.statusCode = hits === 1 ? 500 : 200;
  res.end(hits === 1 ? '{"error":"database is locked"}' : '{"instances":[]}');
});
await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve));
const baseUrl = `http://127.0.0.1:${server.address().port}`;
try {
  const current = new MvmClient({ base_url: baseUrl, min_api_version: '0.9.0' });
  await current.ready;
  ok('3.1.0 satisfies min_api_version 0.9.0 (lexicographic)');
  const tooOld = new MvmClient({ base_url: baseUrl, min_api_version: '3.2.0' });
  await assert.rejects(tooOld.ready, { name: 'MvmVersionError' });
  ok('3.1.0 does not satisfy 3.2.0');
  assert.deepEqual(await current.instances.list(), []);
  assert.equal(hits, 2);
  ok('a GET is retried after a 500');
} finally {
  server.close();
}
console.log(`\n${checks} checks passed`);

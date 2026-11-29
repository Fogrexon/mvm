#!/usr/bin/env node
/** Run the same conformance files as the Python runner, using Node's fetch. */

import { spawn } from 'node:child_process';
import { readFile, readdir, unlink, mkdir } from 'node:fs/promises';
import { existsSync } from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { createHash } from 'node:crypto';
import { MvmClient } from '../src/index.js';

const here = path.dirname(fileURLToPath(import.meta.url));
const repo = path.resolve(process.argv[2] ?? path.join(here, '../../..'));
const contract = path.join(repo, 'sdk/contract');
const infoPath = path.join(contract, 'harness-info.json');

function check(cond, message) {
  if (!cond) throw new Error(message);
}

async function waitInfo(proc) {
  const deadline = Date.now() + 20000;
  while (Date.now() < deadline) {
    if (existsSync(infoPath)) {
      try {
        return JSON.parse(await readFile(infoPath, 'utf8'));
      } catch { /* still being written */ }
    }
    if (proc.exitCode !== null) throw new Error(`harness exited with ${proc.exitCode}`);
    await new Promise((resolve) => setTimeout(resolve, 50));
  }
  throw new Error('harness did not start in 20s');
}

function plain(value) {
  if (Array.isArray(value)) return value.map(plain);
  if (value && typeof value === 'object') {
    const { extra, ...rest } = value;
    return { ...extra, extra, ...rest };
  }
  return value;
}

async function runCase(client, limited, testCase) {
  const call = testCase.call;
  const kwargs = { ...(call.kwargs ?? {}) };
  let stdin = null;
  if ('stdin_b64' in kwargs) {
    stdin = Buffer.from(kwargs.stdin_b64, 'base64');
    delete kwargs.stdin_b64;
    kwargs.stdin = stdin;
  }
  const target = testCase.auth === 'limited' ? limited : client;
  const parts = call.method.split('.');
  const receiver = parts.slice(0, -1).reduce((acc, part) => acc[part], target);
  const obj = receiver?.[parts.at(-1)];
  check(typeof obj === 'function', `${testCase.name}: no method ${call.method}`);

  const expect = testCase.expect;
  let value;
  try {
    value = plain(await obj.apply(receiver, [...(call.args ?? []), kwargs]));
  } catch (exc) {
    check(expect.error, `${testCase.name}: unexpected ${exc.name}: ${exc.message}`);
    check(exc.name === expect.error.type,
      `${testCase.name}: error type ${exc.name} != ${expect.error.type}`);
    check(Number(exc.status ?? -1) === Number(expect.error.status),
      `${testCase.name}: error status ${exc.status} != ${expect.error.status}`);
    if ('code' in expect.error)
      check(exc.code === expect.error.code,
        `${testCase.name}: code ${exc.code} != ${expect.error.code}`);
    if (expect.error.message_contains)
      check(String(exc.message).includes(expect.error.message_contains),
        `${testCase.name}: message ${JSON.stringify(exc.message)} lacks ${expect.error.message_contains}`);
    return;
  }
  check(!expect.error, `${testCase.name}: expected ${expect.error?.type}, got ${JSON.stringify(value)}`);
  const subject = expect.list ? value[0] : value;
  check(subject && typeof subject === 'object',
    `${testCase.name}: expected an object, got ${JSON.stringify(subject)}`);
  for (const key of expect.keys ?? [])
    check(key in subject, `${testCase.name}: missing key ${key}`);
  for (const [key, wanted] of Object.entries(expect.equals ?? {}))
    check(JSON.stringify(subject[key]) === JSON.stringify(wanted),
      `${testCase.name}: ${key}=${JSON.stringify(subject[key])} != ${JSON.stringify(wanted)}`);
  for (const [key, wanted] of Object.entries(expect.extra_equals ?? {}))
    check(subject.extra?.[key] === wanted,
      `${testCase.name}: extra[${key}] was not preserved`);
  if (expect.stdout_md5_of_stdin) {
    const digest = createHash('md5').update(stdin).digest('hex');
    check(String(subject.stdout ?? '').split(/\s+/)[0] === digest,
      `${testCase.name}: stdout is not md5 of the stdin payload`);
  }
}

let proc;
try {
  await unlink(infoPath).catch(() => {});
  await mkdir(path.dirname(infoPath), { recursive: true });
  proc = spawn('python3',
    [path.join(contract, 'harness.py'), repo, infoPath],
    { stdio: ['ignore', 'ignore', 'pipe'] });
  const info = await waitInfo(proc);
  const client = new MvmClient({ base_url: info.base_url, token: info.token, check: false });
  const limited = new MvmClient({ base_url: info.base_url,
    token: info.limited_token, check: false });

  const files = (await readdir(path.join(contract, 'conformance')))
    .filter((name) => name.endsWith('.json')).sort();
  let count = 0;
  for (const name of files) {
    const testCase = JSON.parse(await readFile(path.join(contract, 'conformance', name), 'utf8'));
    await runCase(client, limited, testCase);
    count += 1;
    console.log(`ok ${String(count).padStart(2, '0')} - ${testCase.name}`);
  }
  console.log(`\nNode: ${count} conformance cases passed`);
} catch (exc) {
  console.error(`FAIL: ${exc.message}`);
  process.exitCode = 1;
} finally {
  if (proc && proc.exitCode === null) proc.kill('SIGTERM');
  await unlink(infoPath).catch(() => {});
}

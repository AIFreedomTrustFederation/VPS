import test from 'node:test';
import assert from 'node:assert/strict';
import { chmodSync, existsSync, mkdtempSync, readFileSync, rmSync, statSync, writeFileSync } from 'node:fs';
import { createPrivateKey, randomBytes } from 'node:crypto';
import { execFileSync } from 'node:child_process';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { close, fakeClock, gatewayText, startFakeMox, startRelay, testConfig, FROM } from './helpers.mjs';
import { parseRegistry, signWorkloadRequest } from '../src/workload.mjs';
import { enroll, keygen, revoke, send } from '../../scripts/aift-mail-workload.mjs';

const DOMAIN = 'mail.aifreedomtrust.com';
const CLI = fileURLToPath(new URL('../../scripts/aift-mail-workload.mjs', import.meta.url));
const programs = {
  booksmith: { id: 'booksmith', repository: 'AIFreedomTrustFederation/booksmith-ai', from: `Booksmith AI <booksmith@${DOMAIN}>`, baseUrl: 'https://booksmith.aifreedomtrust.com' },
  hermes: { id: 'hermes', repository: 'AIFreedomTrustFederation/VPS', from: `Hermes <hermes@${DOMAIN}>`, baseUrl: 'https://id.aifreedomtrust.com' },
};

async function rig(t, { config = {}, dailyCap = 10 } = {}) {
  const dir = mkdtempSync(join(tmpdir(), 'aift-workload-'));
  const clock = fakeClock();
  const registry = join(dir, 'registry.json');
  const entries = {};
  for (const [name, p] of Object.entries(programs)) {
    entries[name] = keygen({ ...p, keyFile: join(dir, `${name}.pem`), dailyCap, now: clock.now() });
    enroll({ registry, entry: entries[name], senderDomain: DOMAIN });
  }
  const mox = await startFakeMox();
  const relay = await startRelay({ config: testConfig({ workloadRegistryFile: registry, workloadAudience: DOMAIN, ...config }), clock, moxUrl: mox.url, stateDir: join(dir, 'state') });
  t.after(async () => { await close(mox.server, relay.server); rmSync(dir, { recursive: true, force: true }); });
  const message = (name, to = 'reader@example.org') => ({ from: programs[name].from, to, subject: 'Confirm', text: gatewayText(`${programs[name].baseUrl}/verify?token=abc`) });
  const as = (name, msg = message(name), extra = {}) => send({ keyFile: join(dir, `${name}.pem`), id: name, url: relay.url, audience: DOMAIN, message: msg, now: clock.now(), ...extra });
  const raw = (name, { body = JSON.stringify(message(name)), sent = body, ...over } = {}) => {
    const header = signWorkloadRequest({ privateKey: createPrivateKey(readFileSync(join(dir, `${name}.pem`))), id: name, kid: entries[name].keys[0].kid, audience: DOMAIN, rawBody: Buffer.from(body), timestamp: Math.floor(clock.now() / 1000), nonce: randomBytes(16).toString('hex'), ...over });
    return { header, post: (h = header) => fetch(`${relay.url}/v1/workload/send`, { method: 'POST', headers: { 'content-type': 'application/json', 'x-aift-workload': h }, body: sent }) };
  };
  return { dir, clock, registry, entries, mox, relay, message, as, raw };
}

test('an enrolled program sends as itself with no shared secret', async (t) => {
  const r = await rig(t);
  assert.equal((await r.as('booksmith')).status, 202);
  assert.deepEqual(r.mox.calls[0].request.From, [{ Name: 'Booksmith AI', Address: `booksmith@${DOMAIN}` }]);
  const state = readFileSync(join(r.dir, 'state', 'relay-state.json'), 'utf8');
  assert.doesNotMatch(state + r.relay.lines.join(''), /reader@example|token=abc|sig=/);
});

test('a program cannot send as another sender or link to another program', async (t) => {
  const r = await rig(t);
  assert.equal((await r.as('booksmith', r.message('hermes'))).body.error, 'sender_not_allowed');
  assert.equal((await r.as('booksmith', { ...r.message('booksmith'), from: FROM })).body.error, 'sender_not_allowed');
  assert.equal((await r.as('booksmith', { ...r.message('hermes'), from: programs.booksmith.from })).body.error, 'link_not_allowed');
  assert.equal(r.mox.calls.length, 0);
});

test('every authentication failure gets the same answer and reaches no mail server', async (t) => {
  const r = await rig(t);
  const nowS = Math.floor(r.clock.now() / 1000);
  const good = r.raw('booksmith').header;
  const cases = {
    'stolen identity name': r.raw('booksmith', { id: 'hermes' }),
    'right name, foreign key id': r.raw('booksmith', { id: 'hermes', kid: r.entries.hermes.keys[0].kid }),
    'unknown identity': r.raw('booksmith', { id: 'nobody' }),
    'changed body': r.raw('booksmith', { sent: JSON.stringify(r.message('booksmith', 'victim@example.org')) }),
    'another relay': r.raw('booksmith', { audience: 'node-2.aifreedomtrust.com' }),
    'another route': r.raw('booksmith', { path: '/v1/send' }),
    stale: r.raw('booksmith', { timestamp: nowS - 301 }),
    future: r.raw('booksmith', { timestamp: nowS + 61 }),
  };
  for (const [name, c] of Object.entries(cases)) {
    const res = await c.post();
    assert.equal(res.status, 401, name);
    assert.equal((await res.json()).error, 'workload_unauthorized', name);
  }
  for (const bad of ['', 'x', good.replace(',kid=', ', kid='), `${good},${good}`, good.replace('id=booksmith', 'id=__proto__'), good.slice(0, -1)]) {
    assert.equal((await r.raw('booksmith').post(bad)).status, 401, bad.slice(0, 30));
  }
  assert.equal(r.mox.calls.length, 0);
});

test('a replay is refused, also when sent concurrently and after a restart', async (t) => {
  const r = await rig(t);
  const c = r.raw('booksmith');
  const statuses = (await Promise.all([c.post(), c.post(), c.post()])).map((x) => x.status).sort();
  assert.deepEqual(statuses, [202, 409, 409]);
  const again = await startRelay({ config: testConfig({ workloadRegistryFile: r.registry, workloadAudience: DOMAIN }), clock: r.clock, moxUrl: r.mox.url, stateDir: join(r.dir, 'state') });
  t.after(() => close(again.server));
  const body = JSON.stringify(r.message('booksmith'));
  const res = await fetch(`${again.url}/v1/workload/send`, { method: 'POST', headers: { 'content-type': 'application/json', 'x-aift-workload': c.header }, body });
  assert.equal(res.status, 409);
  assert.equal(r.mox.calls.length, 1);
});

test('revocation and key expiry apply at once, and rotation overlaps', async (t) => {
  const r = await rig(t);
  const second = keygen({ ...programs.booksmith, keyFile: join(r.dir, 'booksmith-2.pem'), now: r.clock.now() });
  enroll({ registry: r.registry, entry: second, senderDomain: DOMAIN });
  revoke({ registry: r.registry, id: 'booksmith', kid: r.entries.booksmith.keys[0].kid, senderDomain: DOMAIN });
  assert.equal((await r.as('booksmith')).status, 401);
  assert.equal((await r.as('booksmith', undefined, { keyFile: join(r.dir, 'booksmith-2.pem') })).status, 202);
  assert.equal((await r.as('hermes', r.message('hermes', 'other@example.org'))).status, 202);
  revoke({ registry: r.registry, id: 'booksmith', senderDomain: DOMAIN });
  assert.equal((await r.as('booksmith', undefined, { keyFile: join(r.dir, 'booksmith-2.pem') })).status, 401);
  const third = keygen({ ...programs.booksmith, keyFile: join(r.dir, 'booksmith-3.pem'), now: r.clock.now() });
  assert.throws(() => enroll({ registry: r.registry, entry: third, senderDomain: DOMAIN }), /revoked/);
  r.clock.advance(91 * 86400000);
  assert.equal((await r.as('hermes')).status, 401);
});

test('one program cannot spend another program\'s allowance', async (t) => {
  const r = await rig(t, { dailyCap: 2 });
  for (const to of ['a@example.org', 'b@example.org']) assert.equal((await r.as('booksmith', r.message('booksmith', to))).status, 202);
  const over = await r.as('booksmith', r.message('booksmith', 'c@example.org'));
  assert.deepEqual([over.status, over.body.error], [429, 'workload_daily_cap']);
  assert.equal((await r.as('hermes', r.message('hermes', 'd@example.org'))).status, 202);
});

test('a missing, malformed or writable registry fails closed', async (t) => {
  const r = await rig(t);
  const good = readFileSync(r.registry, 'utf8');
  for (const content of ['{', '{}', good.replace('"dailyCap": 10', '"dailyCap": "10"')]) {
    writeFileSync(r.registry, content);
    assert.equal((await r.as('booksmith')).status, 503);
  }
  writeFileSync(r.registry, good);
  chmodSync(r.registry, 0o666);
  assert.equal((await r.as('booksmith')).status, 503);
  chmodSync(r.registry, 0o644);
  assert.equal((await r.as('booksmith')).status, 202);
  rmSync(r.registry);
  assert.equal((await r.as('booksmith')).status, 503);
});

test('the route is absent by default and obeys the kill switch', async (t) => {
  assert.equal((await (await rig(t, { config: { workloadRegistryFile: null } })).as('booksmith')).status, 404);
  assert.equal((await (await rig(t, { config: { disabled: true } })).as('booksmith')).status, 503);
});

test('the registry refuses duplicates, foreign domains, long-lived keys and unknown fields', (t) => {
  const dir = mkdtempSync(join(tmpdir(), 'aift-registry-'));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const entry = keygen({ ...programs.booksmith, keyFile: join(dir, 'k.pem') });
  const other = keygen({ ...programs.hermes, keyFile: join(dir, 'h.pem') });
  const parse = (...workloads) => parseRegistry({ schema: 'aift.mail.workloads.v1', workloads }, { senderDomain: DOMAIN });
  assert.equal(parse(entry, other).size, 2);
  const bad = {
    registry_id_duplicate: [entry, { ...other, id: 'booksmith' }],
    registry_from_duplicate: [entry, { ...other, from: entry.from }],
    registry_key_duplicate: [entry, { ...other, keys: entry.keys }],
    registry_from_domain: [{ ...entry, from: 'Booksmith <booksmith@example.org>' }],
    registry_repository_invalid: [{ ...entry, repository: 'someone-else/booksmith' }],
    registry_unexpected_field: [{ ...entry, password: 'x' }],
    registry_scope_invalid: [{ ...entry, scopes: ['*'] }],
    registry_base_url_invalid: [{ ...entry, baseUrl: 'http://booksmith.aifreedomtrust.com' }],
    registry_kid_mismatch: [{ ...entry, keys: [{ ...entry.keys[0], kid: '0'.repeat(16) }] }],
    registry_key_lifetime: [{ ...entry, keys: [{ ...entry.keys[0], notAfter: '2099-01-01T00:00:00Z' }] }],
  };
  for (const [reason, workloads] of Object.entries(bad)) assert.throws(() => parse(...workloads), { reason }, reason);
});

test('rotation cannot change an identity, and the client refuses unsafe use', async (t) => {
  const r = await rig(t);
  const changed = keygen({ ...programs.booksmith, baseUrl: 'https://aifreedomtrust.com', keyFile: join(r.dir, 'x.pem') });
  assert.throws(() => enroll({ registry: r.registry, entry: changed, senderDomain: DOMAIN }), /baseUrl differs/);
  assert.throws(() => keygen({ ...programs.booksmith, keyFile: join(r.dir, 'booksmith.pem') }), { code: 'EEXIST' });
  await assert.rejects(r.as('booksmith', undefined, { url: 'http://relay.example.org' }), /https/);
  chmodSync(join(r.dir, 'booksmith.pem'), 0o644);
  await assert.rejects(r.as('booksmith'), /0600/);
});

test('command line: keygen, enroll, check and revoke without printing a private key', (t) => {
  const dir = mkdtempSync(join(tmpdir(), 'aift-cli-'));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const run = (...args) => execFileSync(process.execPath, [CLI, ...args], { encoding: 'utf8' });
  const p = programs.booksmith;
  const key = join(dir, 'key.pem');
  const out = run('keygen', '--key-file', key, '--id', p.id, '--repository', p.repository, '--from', p.from, '--base-url', p.baseUrl);
  assert.equal(statSync(key).mode & 0o777, 0o600);
  assert.doesNotMatch(out, /PRIVATE/);
  writeFileSync(join(dir, 'entry.json'), out);
  const registry = join(dir, 'registry.json');
  run('enroll', '--registry', registry, '--entry-file', join(dir, 'entry.json'));
  assert.match(run('check', '--registry', registry), /valid: 1/);
  run('revoke', '--registry', registry, '--id', p.id);
  assert.equal(JSON.parse(readFileSync(registry, 'utf8')).workloads[0].revoked, true);
  assert.equal(existsSync(`${registry}.lock`), false);
});

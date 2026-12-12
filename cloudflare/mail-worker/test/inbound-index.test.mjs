import test from 'node:test';
import assert from 'node:assert/strict';
import worker from '../src/index.mjs';
import { handleInbound, MAX_INBOUND_BYTES } from '../src/inbound.mjs';
import { loadConfig } from '../src/config.mjs';
import { baseEnv, fakeD1, fakeEmail, HAVE_SQLITE, signedRequest, goodBody, NOW } from './helpers.mjs';

const opts = { skip: !HAVE_SQLITE && 'node:sqlite is not available on this Node' };

function fakeMessage({ to = 'hello@aifreedomtrust.com', from = 'someone@sender.example', size = 1200 } = {}) {
  const m = { to, from, rawSize: size, headers: new Headers({ 'authentication-results': 'mx.cloudflare.net; spf=pass; dkim=pass; dmarc=pass', subject: 'secret subject' }), rejected: null, forwarded: [] };
  m.setReject = (r) => { m.rejected = r; };
  m.forward = async (addr) => { m.forwarded.push(addr); };
  return m;
}
const env = (over = {}) => ({ DB: fakeD1(), MAIL_INBOUND_ADDRESSES: 'hello@aifreedomtrust.com, ops@aifreedomtrust.com', MAIL_FORWARD_TO: 'founder@example.org', ...over });

test('inbound: known address is forwarded untouched to the verified target and only metadata is stored', opts, async () => {
  const e = env();
  const m = fakeMessage();
  assert.equal(await handleInbound(m, e, { now: () => NOW }), 'forwarded');
  assert.deepEqual(m.forwarded, ['founder@example.org']);
  assert.equal(m.rejected, null);
  const rows = e.DB.sqlite.prepare('SELECT * FROM inbound').all();
  assert.equal(rows.length, 1);
  assert.equal(rows[0].from_domain, 'sender.example');
  assert.equal(rows[0].action, 'forwarded');
  const dump = JSON.stringify(rows);
  assert.equal(dump.includes('someone@'), false, 'sender address not stored');
  assert.equal(dump.includes('secret subject'), false, 'subject not stored');
});

test('inbound: unknown address, oversize and missing target are rejected, never forwarded', opts, async () => {
  const e = env();
  const unknown = fakeMessage({ to: 'nobody@aifreedomtrust.com' });
  assert.equal(await handleInbound(unknown, e, { now: () => NOW }), 'rejected_unknown');
  assert.equal(unknown.rejected, 'Address does not exist');
  const big = fakeMessage({ size: MAX_INBOUND_BYTES + 1 });
  assert.equal(await handleInbound(big, e, { now: () => NOW }), 'rejected_size');
  const noTarget = fakeMessage();
  assert.equal(await handleInbound(noTarget, env({ MAIL_FORWARD_TO: '' }), { now: () => NOW }), 'rejected_no_target');
  assert.ok(noTarget.rejected);
  for (const m of [unknown, big, noTarget]) assert.deepEqual(m.forwarded, []);
});

test('inbound: a failing metadata write does not lose the message', opts, async () => {
  const e = env({ DB: { prepare: () => { throw new Error('d1 down'); } } });
  const m = fakeMessage();
  assert.equal(await handleInbound(m, e, { now: () => NOW }), 'forwarded');
  assert.deepEqual(m.forwarded, ['founder@example.org']);
});

test('config: refuses missing or short secrets and a bad base URL', () => {
  assert.throws(() => loadConfig(baseEnv({ MAIL_RELAY_HMAC_SECRET: 'short' })), /at least 32/);
  assert.throws(() => loadConfig(baseEnv({ MAIL_RELAY_HASH_KEY: '' })), /not configured/);
  assert.throws(() => loadConfig(baseEnv({ MAIL_PUBLIC_BASE_URL: 'http://booksmith.aifreedomtrust.com' })), /https/);
  assert.throws(() => loadConfig(baseEnv({ MAIL_WARMUP_START: 'soon' })), /YYYY-MM-DD/);
  assert.equal(loadConfig(baseEnv()).sender.address, 'no-reply@mail.aifreedomtrust.com');
});

test('index: fetch wires config, D1 and the send_email binding; misconfiguration is a 500 without detail', opts, async () => {
  const email = fakeEmail();
  const goodEnv = { ...baseEnv(), DB: fakeD1(), EMAIL: email };
  const realNow = Date.now;
  Date.now = () => NOW;
  try {
    const res = await worker.fetch(await signedRequest(goodBody()), goodEnv);
    assert.equal(res.status, 202);
    assert.equal(email.sent.length, 1);
    const bad = await worker.fetch(await signedRequest(goodBody()), { ...goodEnv, MAIL_RELAY_HMAC_SECRET: undefined });
    assert.equal(bad.status, 500);
    assert.deepEqual(await bad.json(), { error: 'misconfigured' });
  } finally {
    Date.now = realNow;
  }
});

test('index: email() and scheduled() handlers exist; scheduled prunes', opts, async () => {
  const e = { ...baseEnv(), ...env() };
  const m = fakeMessage();
  await worker.email(m, e);
  assert.equal(m.forwarded.length, 1);
  e.DB.sqlite.prepare('INSERT INTO nonces (nonce, at) VALUES (?, ?)').run('old', 1);
  await worker.scheduled({}, e);
  assert.equal(e.DB.sqlite.prepare('SELECT COUNT(*) AS n FROM nonces').get().n, 0);
});

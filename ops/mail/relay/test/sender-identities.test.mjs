// Sender identities on the Node relay: configuration, and the From that reaches Mox.
import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdtempSync, writeFileSync, chmodSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { loadConfig } from '../src/config.mjs';
import { buildSenderIdentities, parseFrom, normalizeBaseUrl, SENDER_IDENTITY_TABLE } from '../src/policy.mjs';
import { signWebhook, verificationLink } from './fixtures/gateway/email.mjs';
import { startFakeMox, startRelay, testConfig, fakeClock, close, gatewayText, token, FROM, BASE, SECRET } from './helpers.mjs';

const D = 'mail.aifreedomtrust.com';
const HERMES_KEY = 'test-only-hermes-sender-key-0123456789abcdef';
const raw = (k) => SENDER_IDENTITY_TABLE[k] + ' <' + k + '@' + D + '>';
const sender = { raw: FROM, ...parseFrom(FROM) };

function env(extra = {}) {
  const dir = mkdtempSync(join(tmpdir(), 'relay-ident-'));
  const put = (n, value = 'x'.repeat(40)) => { const p = join(dir, n); writeFileSync(p, value + '\n'); chmodSync(p, 0o600); return p; };
  return { dir, env: { MAIL_FROM: FROM, MAIL_PUBLIC_BASE_URL: BASE, MAIL_RELAY_HMAC_SECRET_FILE: put('h'), MAIL_RELAY_HASH_KEY_FILE: put('k'), MOX_WEBHOOK_TOKEN_FILE: put('w'), MOX_WEBAPI_PASSWORD_FILE: put('p'), MAIL_SENDER_HMAC_HERMES_FILE: put('hermes', HERMES_KEY), MAIL_SENDER_HMAC_BOOKSMITH_FILE: put('booksmith', 'test-only-booksmith-sender-key-0123456789abcdef'), ...extra } };
}

test('config: MAIL_SENDER_IDENTITIES is empty by default (default deny) and validated when set', () => {
  const a = env();
  const b = env({ MAIL_SENDER_IDENTITIES: 'hermes, booksmith' });
  const c = env({ MAIL_SENDER_IDENTITIES: 'root' });
  try {
    assert.deepEqual([...loadConfig(a.env).identities.keys()], [FROM]);
    assert.deepEqual([...loadConfig(b.env).identities.keys()], [FROM, raw('hermes'), raw('booksmith')]);
    assert.throws(() => loadConfig(c.env), /MAIL_SENDER_IDENTITIES: unknown identity/);
  } finally { for (const x of [a, b, c]) rmSync(x.dir, { recursive: true, force: true }); }
});

test('loopback/test senders can never carry the production identities', () => {
  const x = env({ MAIL_FROM: 'no-reply@localhost', MAIL_ALLOW_LOCALHOST_SENDER: '1', MAIL_SENDER_IDENTITIES: 'hermes' });
  try { assert.throws(() => loadConfig(x.env), /require the default sender/); } finally { rmSync(x.dir, { recursive: true, force: true }); }
});

async function post(url, body, clock, secret = SECRET) {
  const text = JSON.stringify(body);
  const res = await fetch(url + '/v1/send', { method: 'POST', headers: { 'content-type': 'application/json', 'x-aift-signature': signWebhook(secret, Math.floor(clock.now() / 1000), text) }, body: text });
  return { status: res.status, json: await res.json() };
}
const body = (from) => ({ from, to: 'reader@example.org', subject: 'Hello', text: gatewayText(verificationLink(BASE, token())) });

test('the From handed to Mox is the identity that was validated, not the default', async () => {
  const mox = await startFakeMox();
  const clock = fakeClock();
  const cfg = testConfig({ identities: buildSenderIdentities(sender, ['hermes']), senderHmacSecrets: new Map([['hermes', [HERMES_KEY]]]) });
  const relay = await startRelay({ config: cfg, moxUrl: mox.url, clock });
  try {
    assert.equal((await post(relay.url, body(raw('hermes')), clock)).status, 401);
    assert.equal((await post(relay.url, body(FROM), clock, HERMES_KEY)).status, 401);
    assert.equal(mox.calls.length, 0);
    const r = await post(relay.url, body(raw('hermes')), clock, HERMES_KEY);
    assert.equal(r.status, 202);
    assert.deepEqual(mox.calls[0].request.From, [{ Name: 'Hermes (AI Freedom Trust Federation)', Address: 'hermes@' + D }]);
    // Enabled in the table but not switched on here: refused, nothing reaches Mox.
    clock.advance(61000);
    const r2 = await post(relay.url, body(raw('booksmith')), clock);
    assert.equal(r2.status, 422);
    assert.equal(r2.json.error, 'sender_not_allowed');
    // Case / whitespace variants of an enabled identity are refused.
    for (const from of [raw('hermes').toUpperCase(), ' ' + raw('hermes'), raw('hermes') + ' ', 'hermes@' + D, 'Booksmith AI <hermes@' + D + '>']) {
      clock.advance(1000);
      assert.equal((await post(relay.url, body(from), clock)).json.error, 'sender_not_allowed', JSON.stringify(from));
    }
    assert.equal(mox.calls.length, 1);
    // The default sender is unchanged.
    clock.advance(61000);
    assert.equal((await post(relay.url, body(FROM), clock)).status, 202);
    assert.deepEqual(mox.calls[1].request.From, [{ Name: 'AI Freedom Trust Federation', Address: 'no-reply@' + D }]);
  } finally { await close(relay.server, mox.server); }
});

test('without identities configured, the relay behaves exactly as before (default only)', async () => {
  const mox = await startFakeMox();
  const clock = fakeClock();
  const relay = await startRelay({ config: testConfig(), moxUrl: mox.url, clock });
  try {
    assert.equal((await post(relay.url, body(raw('hermes')), clock)).json.error, 'sender_not_allowed');
    assert.equal(mox.calls.length, 0);
    assert.equal((await post(relay.url, body(FROM), clock)).status, 202);
  } finally { await close(relay.server, mox.server); }
});


test('Node config fails closed for absent or reused sender secret files', () => {
  const missing = env({ MAIL_SENDER_IDENTITIES: 'hermes', MAIL_SENDER_HMAC_HERMES_FILE: '' });
  const reused = env({ MAIL_SENDER_IDENTITIES: 'hermes' });
  try {
    assert.throws(() => loadConfig(missing.env), /MAIL_SENDER_HMAC_HERMES/);
    reused.env.MAIL_SENDER_HMAC_HERMES_FILE = reused.env.MAIL_RELAY_HMAC_SECRET_FILE;
    assert.throws(() => loadConfig(reused.env), /distinct/);
  } finally { for (const x of [missing, reused]) rmSync(x.dir, { recursive: true, force: true }); }
});

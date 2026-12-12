import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdtempSync, writeFileSync, rmSync, readFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { FetchEmailSender, signWebhook, verificationLink } from './fixtures/gateway/email.mjs';
import { startFakeMox, startRelay, testConfig, fakeClock, close, gatewayText, token, FROM, BASE, SECRET } from './helpers.mjs';

function payload(to = 'reader@example.org', link = verificationLink(BASE, token())) {
  return { from: FROM, to, subject: 'Confirm your AI Freedom Trust email', text: gatewayText(link) };
}

async function postSigned(url, body, { t, secret = SECRET, header } = {}) {
  const raw = JSON.stringify(body);
  const sig = header ?? signWebhook(secret, t, raw);
  const res = await fetch(`${url}/v1/send`, { method: 'POST', headers: { 'content-type': 'application/json', 'x-aift-signature': sig }, body: raw });
  return { status: res.status, json: await res.json(), sig, raw };
}

async function hook(url, body, { token: tok = testConfig().webhookToken, headers = {} } = {}) {
  const res = await fetch(`${url}/internal/mox-webhook`, { method: 'POST', headers: { 'content-type': 'application/json', authorization: `Bearer ${tok}`, ...headers }, body: JSON.stringify(body) });
  return res.status;
}

const tsec = (clock) => Math.floor(clock.now() / 1000);

test('end to end: the real gateway FetchEmailSender is accepted and handed to Mox webapi', async () => {
  const mox = await startFakeMox();
  const relay = await startRelay({ moxUrl: mox.url });
  try {
    const sender = new FetchEmailSender({ url: `${relay.url}/v1/send`, secret: SECRET, from: FROM, allowHttp: true });
    const link = verificationLink(BASE, token());
    const out = await sender.send({ to: 'reader@example.org', subject: 'Confirm your AI Freedom Trust email', text: gatewayText(link) });
    assert.deepEqual(out, { sent: true });
    assert.equal(mox.calls.length, 1);
    const call = mox.calls[0];
    assert.equal(call.url, '/webapi/v0/Send');
    assert.equal(call.headers['content-type'], 'application/x-www-form-urlencoded');
    assert.equal(call.headers.authorization, `Basic ${Buffer.from('no-reply@mail.aifreedomtrust.com:test-password-not-real').toString('base64')}`);
    assert.deepEqual(call.request.From, [{ Name: 'AI Freedom Trust Federation', Address: 'no-reply@mail.aifreedomtrust.com' }]);
    assert.deepEqual(call.request.To, [{ Address: 'reader@example.org' }]);
    assert.equal(call.request.CC, undefined);
    assert.equal(call.request.BCC, undefined);
    assert.ok(call.request.Text.includes(link));
    assert.deepEqual(call.request.Headers, [['Auto-Submitted', 'auto-generated']]);
    assert.equal(relay.store.state.counters.queued, 1);
  } finally { await close(mox.server, relay.server); }
});

test('bad signature, replay, and stale timestamps are refused before Mox is called', async () => {
  const clock = fakeClock();
  const mox = await startFakeMox();
  const relay = await startRelay({ moxUrl: mox.url, clock });
  try {
    const p = payload();
    assert.equal((await postSigned(relay.url, p, { t: tsec(clock), secret: 'wrong-secret-wrong-secret-wrong-secret!!' })).status, 401);
    assert.equal((await postSigned(relay.url, p, { t: tsec(clock) - 301 })).status, 401);
    const first = await postSigned(relay.url, p, { t: tsec(clock) });
    assert.equal(first.status, 202);
    // Exact same signed request again (a captured request being replayed).
    const res = await fetch(`${relay.url}/v1/send`, { method: 'POST', headers: { 'content-type': 'application/json', 'x-aift-signature': first.sig }, body: first.raw });
    assert.equal(res.status, 409);
    assert.equal(mox.calls.length, 1);
  } finally { await close(mox.server, relay.server); }
});

test('replay cache survives a restart (persisted to the state dir)', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'relay-state-'));
  const clock = fakeClock();
  const mox = await startFakeMox();
  let relay = await startRelay({ moxUrl: mox.url, clock, stateDir: dir });
  try {
    const first = await postSigned(relay.url, payload(), { t: tsec(clock) });
    assert.equal(first.status, 202);
    await close(relay.server);
    relay = await startRelay({ moxUrl: mox.url, clock, stateDir: dir });
    const res = await fetch(`${relay.url}/v1/send`, { method: 'POST', headers: { 'content-type': 'application/json', 'x-aift-signature': first.sig }, body: first.raw });
    assert.equal(res.status, 409);
  } finally { await close(mox.server, relay.server); rmSync(dir, { recursive: true, force: true }); }
});

test('per-recipient caps: 60 s spacing, 5 per hour, 10 per day', async () => {
  const clock = fakeClock();
  const mox = await startFakeMox();
  // Past warm-up, so the global budget does not interfere with this test.
  const relay = await startRelay({ moxUrl: mox.url, clock, config: testConfig({ warmupStart: '2026-01-01' }) });
  try {
    const to = 'capped@example.org';
    assert.equal((await postSigned(relay.url, payload(to), { t: tsec(clock) })).status, 202);
    clock.advance(30_000);
    const spaced = await postSigned(relay.url, payload(to), { t: tsec(clock) });
    assert.deepEqual([spaced.status, spaced.json.error], [429, 'recipient_spacing']);
    for (let i = 0; i < 4; i += 1) { clock.advance(61_000); assert.equal((await postSigned(relay.url, payload(to), { t: tsec(clock) })).status, 202); }
    clock.advance(61_000);
    const hourly = await postSigned(relay.url, payload(to), { t: tsec(clock) });
    assert.deepEqual([hourly.status, hourly.json.error], [429, 'recipient_hourly_cap']);
    clock.advance(60 * 60_000);
    for (let i = 0; i < 5; i += 1) { clock.advance(61_000); assert.equal((await postSigned(relay.url, payload(to), { t: tsec(clock) })).status, 202); }
    clock.advance(60 * 60_000);
    const daily = await postSigned(relay.url, payload(to), { t: tsec(clock) });
    assert.deepEqual([daily.status, daily.json.error], [429, 'recipient_daily_cap']);
    // Another recipient is unaffected.
    assert.equal((await postSigned(relay.url, payload('other@example.org'), { t: tsec(clock) })).status, 202);
    assert.equal(mox.calls.length, 11);
  } finally { await close(mox.server, relay.server); }
});

test('warm-up daily cap applies across all recipients', async () => {
  const clock = fakeClock(Date.UTC(2026, 11, 8, 1, 0, 0));
  const mox = await startFakeMox();
  const relay = await startRelay({ moxUrl: mox.url, clock, config: testConfig({ warmupStart: '2026-12-08' }) });
  try {
    for (let i = 0; i < 10; i += 1) assert.equal((await postSigned(relay.url, payload(`user${i}@example.org`), { t: tsec(clock) })).status, 202);
    const over = await postSigned(relay.url, payload('user10@example.org'), { t: tsec(clock) });
    assert.deepEqual([over.status, over.json.error], [429, 'daily_cap']);
    assert.equal(mox.calls.length, 10);
    clock.advance(24 * 60 * 60_000); // next UTC day, still week 0
    assert.equal((await postSigned(relay.url, payload('user10@example.org'), { t: tsec(clock) })).status, 202);
  } finally { await close(mox.server, relay.server); }
});

test('kill switch: env flag and kill file both answer 503 and never call Mox', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'relay-kill-'));
  const killFile = join(dir, 'KILL');
  const clock = fakeClock();
  const mox = await startFakeMox();
  const a = await startRelay({ moxUrl: mox.url, clock, config: testConfig({ disabled: true }) });
  const b = await startRelay({ moxUrl: mox.url, clock, config: testConfig({ killSwitchFile: killFile }) });
  try {
    assert.equal((await postSigned(a.url, payload(), { t: tsec(clock) })).status, 503);
    assert.equal((await postSigned(b.url, payload('k1@example.org'), { t: tsec(clock) })).status, 202);
    writeFileSync(killFile, '');
    assert.equal((await postSigned(b.url, payload('k2@example.org'), { t: tsec(clock) })).status, 503);
    const health = await (await fetch(`${b.url}/healthz`)).json();
    assert.equal(health.status, 'disabled');
    rmSync(killFile);
    assert.equal((await postSigned(b.url, payload('k3@example.org'), { t: tsec(clock) })).status, 202);
    assert.equal(mox.calls.length, 2);
  } finally { await close(mox.server, a.server, b.server); rmSync(dir, { recursive: true, force: true }); }
});

test('suppression: a hard bounce webhook suppresses the address; later sends get 202 without delivery', async () => {
  const clock = fakeClock();
  const mox = await startFakeMox();
  const relay = await startRelay({ moxUrl: mox.url, clock });
  try {
    const to = 'gone@example.org';
    assert.equal((await postSigned(relay.url, payload(to), { t: tsec(clock) })).status, 202);
    const queue = Number(Object.keys(relay.store.state.pending)[0]);
    assert.equal(await hook(relay.url, { Version: 0, Event: 'failed', DSN: true, Suppressing: true, QueueMsgID: queue, SMTPCode: 550, SMTPEnhancedCode: '5.1.1', Subject: 'Confirm', Error: 'user unknown gone@example.org' }), 200);
    assert.equal(relay.store.isSuppressed(relay.store.recipientHash(to)), true);
    clock.advance(120_000);
    const again = await postSigned(relay.url, payload(to), { t: tsec(clock) });
    assert.deepEqual([again.status, again.json.status], [202, 'accepted']);
    assert.equal(mox.calls.length, 1);
    assert.equal(relay.store.state.counters.suppressed, 1);
  } finally { await close(mox.server, relay.server); }
});

test('soft failures and delays do not suppress', async () => {
  const clock = fakeClock();
  const mox = await startFakeMox();
  const relay = await startRelay({ moxUrl: mox.url, clock });
  try {
    await postSigned(relay.url, payload('slow@example.org'), { t: tsec(clock) });
    const queue = Number(Object.keys(relay.store.state.pending)[0]);
    assert.equal(await hook(relay.url, { Event: 'delayed', QueueMsgID: queue, SMTPCode: 451, SMTPEnhancedCode: '4.7.1' }), 200);
    assert.equal(relay.store.isSuppressed(relay.store.recipientHash('slow@example.org')), false);
  } finally { await close(mox.server, relay.server); }
});

test('webhook endpoint: bearer token required, proxied (X-Forwarded-For) requests refused', async () => {
  const mox = await startFakeMox();
  const relay = await startRelay({ moxUrl: mox.url });
  try {
    assert.equal(await hook(relay.url, { Event: 'delivered', QueueMsgID: 1 }, { token: 'wrong' }), 401);
    assert.equal(await hook(relay.url, { Event: 'delivered', QueueMsgID: 1 }, { headers: { 'x-forwarded-for': '203.0.113.9' } }), 403);
    assert.equal(await hook(relay.url, { Event: 'delivered', QueueMsgID: 1 }), 200);
  } finally { await close(mox.server, relay.server); }
});

test('45-minute expiry: undelivered handoffs are marked expired; a late delivery is counted', async () => {
  const clock = fakeClock();
  const mox = await startFakeMox();
  const relay = await startRelay({ moxUrl: mox.url, clock });
  try {
    await postSigned(relay.url, payload('late@example.org'), { t: tsec(clock) });
    await postSigned(relay.url, payload('fast@example.org'), { t: tsec(clock) });
    const [q1, q2] = Object.keys(relay.store.state.pending).map(Number);
    await hook(relay.url, { Event: 'delivered', QueueMsgID: q2 });
    clock.advance(44 * 60_000);
    assert.equal(relay.relay.sweep(), 0);
    clock.advance(61_000);
    assert.equal(relay.relay.sweep(), 1);
    assert.equal(relay.store.pending(q1).s, 'expired');
    assert.equal(relay.store.pending(q2).s, 'delivered');
    await hook(relay.url, { Event: 'delivered', QueueMsgID: q1 });
    assert.equal(relay.store.state.counters.delivered_after_expiry, 1);
  } finally { await close(mox.server, relay.server); }
});

test('Mox failure -> 502 to the gateway, with no Mox error text exposed or logged', async () => {
  const clock = fakeClock();
  const mox = await startFakeMox({ status: 400 });
  const relay = await startRelay({ moxUrl: mox.url, clock });
  try {
    const out = await postSigned(relay.url, payload('someone@example.org'), { t: tsec(clock) });
    assert.deepEqual([out.status, out.json.error], [502, 'upstream_unavailable']);
    assert.ok(!relay.lines.join('\n').includes('someone@example.org'));
  } finally { await close(mox.server, relay.server); }
});

test('request shape: oversized body 413, wrong content type 415, policy violation 422, unknown path 404', async () => {
  const clock = fakeClock();
  const mox = await startFakeMox();
  const relay = await startRelay({ moxUrl: mox.url, clock });
  try {
    const big = payload();
    big.text = `${big.text}${' '.repeat(17 * 1024)}`;
    assert.equal((await postSigned(relay.url, big, { t: tsec(clock) })).status, 413);
    const res = await fetch(`${relay.url}/v1/send`, { method: 'POST', headers: { 'content-type': 'text/plain' }, body: 'x' });
    assert.equal(res.status, 415);
    const evil = payload('victim@example.org', 'https://evil.example/login#verify-email=abc');
    const r = await postSigned(relay.url, evil, { t: tsec(clock) });
    assert.deepEqual([r.status, r.json.error], [422, 'link_not_allowed']);
    assert.equal((await fetch(`${relay.url}/nope`)).status, 404);
    assert.equal(mox.calls.length, 0);
  } finally { await close(mox.server, relay.server); }
});

test('optional bearer token is enforced when configured', async () => {
  const clock = fakeClock();
  const mox = await startFakeMox();
  const relay = await startRelay({ moxUrl: mox.url, clock, config: testConfig({ bearerToken: 'bearer-token-0123456789abcdef0123456789' }) });
  try {
    assert.equal((await postSigned(relay.url, payload(), { t: tsec(clock) })).status, 401);
    const sender = new FetchEmailSender({ url: `${relay.url}/v1/send`, secret: SECRET, token: 'bearer-token-0123456789abcdef0123456789', from: FROM, allowHttp: true });
    // FetchEmailSender signs with the real clock; align the relay clock with it.
    clock.t = Date.now();
    assert.deepEqual(await sender.send({ to: 'bearer@example.org', subject: 'Confirm your AI Freedom Trust email', text: gatewayText(verificationLink(BASE, token())) }), { sent: true });
  } finally { await close(mox.server, relay.server); }
});

test('state file holds hashes only: no address, subject or link', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'relay-priv-'));
  const clock = fakeClock();
  const mox = await startFakeMox();
  const relay = await startRelay({ moxUrl: mox.url, clock, stateDir: dir });
  try {
    const link = verificationLink(BASE, token());
    await postSigned(relay.url, payload('private.person@example.org', link), { t: tsec(clock) });
    const state = readFileSync(join(dir, 'relay-state.json'), 'utf8');
    for (const needle of ['private.person', 'example.org', link, 'Confirm your', 'verify-email']) assert.ok(!state.includes(needle), needle);
  } finally { await close(mox.server, relay.server); rmSync(dir, { recursive: true, force: true }); }
});

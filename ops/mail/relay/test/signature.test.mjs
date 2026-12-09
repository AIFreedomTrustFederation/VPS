import test from 'node:test';
import assert from 'node:assert/strict';
import { createHmac } from 'node:crypto';
import { verifySignature, parseSignatureHeader, SignatureError } from '../src/signature.mjs';
import { signWebhook } from './fixtures/gateway/email.mjs';
import { SECRET, NEXT_SECRET } from './helpers.mjs';

const NOW = 1_800_000_000_000;
const T = Math.floor(NOW / 1000);
const body = JSON.stringify({ from: 'A <a@b.cd>', to: 'x@example.org', subject: 's', text: 't' });

test('accepts the exact header produced by the gateway signWebhook', () => {
  const header = signWebhook(SECRET, T, body);
  const out = verifySignature({ header, rawBody: Buffer.from(body), secrets: [SECRET], nowMs: NOW });
  assert.equal(out.timestamp, T);
  assert.match(out.nonce, /^[0-9a-f]{64}$/);
});

test('matches an independently computed HMAC over `${t}.${body}`', () => {
  const v1 = createHmac('sha256', SECRET).update(`${T}.${body}`).digest('hex');
  assert.equal(signWebhook(SECRET, T, body), `t=${T},v1=${v1}`);
  assert.doesNotThrow(() => verifySignature({ header: `t=${T},v1=${v1}`, rawBody: Buffer.from(body), secrets: [SECRET], nowMs: NOW }));
});

test('handles non-ASCII bodies byte-exactly', () => {
  const uni = JSON.stringify({ text: 'héllo ☺ — 日本' });
  const header = signWebhook(SECRET, T, uni);
  assert.doesNotThrow(() => verifySignature({ header, rawBody: Buffer.from(uni, 'utf8'), secrets: [SECRET], nowMs: NOW }));
});

for (const [name, mutate, reason] of [
  ['tampered body', (h) => ({ header: h, rawBody: Buffer.from(body.replace('x@', 'y@')) }), 'signature_invalid'],
  ['wrong secret', () => ({ header: signWebhook('another-secret-that-is-long-enough-000', T, body), rawBody: Buffer.from(body) }), 'signature_invalid'],
  ['missing header', () => ({ header: undefined, rawBody: Buffer.from(body) }), 'signature_missing'],
  ['malformed header', () => ({ header: 'v1=abc,t=1', rawBody: Buffer.from(body) }), 'signature_malformed'],
  ['uppercase hex', (h) => ({ header: h.toUpperCase().replace('T=', 't=').replace('V1=', 'v1='), rawBody: Buffer.from(body) }), 'signature_malformed'],
  ['extra signature element', (h) => ({ header: `${h},v0=00`, rawBody: Buffer.from(body) }), 'signature_malformed'],
]) {
  test(`rejects ${name}`, () => {
    const args = mutate(signWebhook(SECRET, T, body));
    assert.throws(() => verifySignature({ ...args, secrets: [SECRET], nowMs: NOW }), (e) => e instanceof SignatureError && e.reason === reason);
  });
}

test('enforces the timestamp window (300 s past, 60 s future)', () => {
  const ok = (t) => verifySignature({ header: signWebhook(SECRET, t, body), rawBody: Buffer.from(body), secrets: [SECRET], nowMs: NOW });
  assert.doesNotThrow(() => ok(T - 300));
  assert.doesNotThrow(() => ok(T + 60));
  assert.throws(() => ok(T - 301), (e) => e.reason === 'signature_stale');
  assert.throws(() => ok(T + 61), (e) => e.reason === 'signature_future');
});

test('a stale request with a bad signature reports invalid, not stale', () => {
  assert.throws(() => verifySignature({ header: signWebhook('nope-nope-nope-nope-nope-nope-nope-nope', T - 9999, body), rawBody: Buffer.from(body), secrets: [SECRET], nowMs: NOW }), (e) => e.reason === 'signature_invalid');
});

test('rotation: current and next secrets are both accepted', () => {
  for (const s of [SECRET, NEXT_SECRET]) {
    assert.doesNotThrow(() => verifySignature({ header: signWebhook(s, T, body), rawBody: Buffer.from(body), secrets: [SECRET, NEXT_SECRET], nowMs: NOW }));
  }
  assert.throws(() => verifySignature({ header: signWebhook(NEXT_SECRET, T, body), rawBody: Buffer.from(body), secrets: [SECRET], nowMs: NOW }));
});

test('nonce is stable per signature and differs per message', () => {
  const a = verifySignature({ header: signWebhook(SECRET, T, body), rawBody: Buffer.from(body), secrets: [SECRET], nowMs: NOW }).nonce;
  const b = verifySignature({ header: signWebhook(SECRET, T, body), rawBody: Buffer.from(body), secrets: [SECRET], nowMs: NOW }).nonce;
  const other = `${body} `;
  const c = verifySignature({ header: signWebhook(SECRET, T, other), rawBody: Buffer.from(other), secrets: [SECRET], nowMs: NOW }).nonce;
  assert.equal(a, b);
  assert.notEqual(a, c);
});

test('parseSignatureHeader rejects oversized input', () => {
  assert.throws(() => parseSignatureHeader(`t=1,v1=${'a'.repeat(300)}`), SignatureError);
});

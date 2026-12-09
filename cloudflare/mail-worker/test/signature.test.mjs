import test from 'node:test';
import assert from 'node:assert/strict';
import { createHmac } from 'node:crypto';
import { verifySignature, parseSignatureHeader, SignatureError } from '../src/signature.mjs';
import { SECRET, NEXT_SECRET, NOW } from './helpers.mjs';

const enc = new TextEncoder();
const t = Math.floor(NOW / 1000);
const body = enc.encode('{"a":1}');
// Independent reference: Node's own HMAC, the same function the existing relay and the producer use.
const ref = (secret, ts, raw) => createHmac('sha256', secret).update(`${ts}.`).update(raw).digest('hex');
const hdr = (secret, ts = t, raw = body) => `t=${ts},v1=${ref(secret, ts, raw)}`;
const run = (over = {}) => verifySignature({ header: hdr(SECRET), rawBody: body, secrets: [SECRET], nowMs: NOW, ...over });
const reason = async (p) => { try { await p; return null; } catch (e) { assert.ok(e instanceof SignatureError); return e.reason; } };

test('matches the Node HMAC reference and returns a nonce that is not the body', async () => {
  const r = await run();
  assert.equal(r.timestamp, t);
  assert.match(r.nonce, /^[0-9a-f]{64}$/);
});

test('rejects tampered body, wrong secret and a re-serialised body', async () => {
  assert.equal(await reason(run({ rawBody: enc.encode('{"a":2}') })), 'signature_invalid');
  assert.equal(await reason(run({ header: hdr('another-secret-0123456789abcdef-xxxxx') })), 'signature_invalid');
  assert.equal(await reason(run({ rawBody: enc.encode('{"a": 1}') })), 'signature_invalid');
});

test('timestamp window: stale and future rejected, edges accepted', async () => {
  assert.equal(await reason(run({ header: hdr(SECRET, t - 301) })), 'signature_stale');
  assert.equal(await reason(run({ header: hdr(SECRET, t + 61) })), 'signature_future');
  await run({ header: hdr(SECRET, t - 300) });
  await run({ header: hdr(SECRET, t + 60) });
});

test('malformed or missing header', async () => {
  assert.equal(await reason(run({ header: null })), 'signature_missing');
  assert.equal(await reason(run({ header: 'x'.repeat(201) })), 'signature_missing');
  assert.equal(await reason(run({ header: 't=abc,v1=00' })), 'signature_malformed');
  assert.equal(parseSignatureHeader(`t=5,v1=${'a'.repeat(64)}`).timestamp, 5);
});

test('rotation: the next secret also verifies', async () => {
  await run({ header: hdr(NEXT_SECRET), secrets: [SECRET, NEXT_SECRET] });
  assert.equal(await reason(run({ header: hdr(NEXT_SECRET), secrets: [SECRET] })), 'signature_invalid');
});

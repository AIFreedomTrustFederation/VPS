import test from 'node:test';
import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { readFileSync, readdirSync, writeFileSync, rmSync } from 'node:fs';
import { join } from 'node:path';
import { deliverNative, NativeDeliveryError } from '../src/native-delivery.mjs';
import { verificationLink } from './fixtures/gateway/email.mjs';
import {
  startPair, postSigned, token, gatewayText, FROM, BASE, B_DOMAIN, B_SECRET, SECRET, close, listen,
} from './helpers.mjs';

function payload(to = `zechariah@${B_DOMAIN}`, link = verificationLink(BASE, token())) {
  return { from: FROM, to, subject: 'Receipt binding test', text: gatewayText(link) };
}

async function fakeReceiver(handler) {
  const requests = [];
  const { server, url } = await listen((req, res) => {
    const chunks = [];
    req.on('data', (c) => chunks.push(c));
    req.on('end', () => {
      const raw = Buffer.concat(chunks).toString('utf8');
      requests.push({ url: req.url, raw });
      handler(req, res, raw);
    });
  });
  return { server, url, requests };
}

function json(res, status, body, headers = {}) {
  res.writeHead(status, { 'content-type': 'application/json', ...headers });
  res.end(JSON.stringify(body));
}

const sha256 = (raw) => createHash('sha256').update(raw).digest('hex');

const routeFor = (url) => ({ url, secret: SECRET, from: FROM });
const message = { to: `zechariah@${B_DOMAIN}`, subject: 's', text: 't' };

test('sender: a generic 409 replay without a message-bound storage acknowledgment is not success', async () => {
  const rx = await fakeReceiver((req, res) => json(res, 409, { error: 'replay' }));
  try {
    await assert.rejects(
      deliverNative({ route: routeFor(rx.url), message, attempts: 2, sleep: async () => {} }),
      (err) => err instanceof NativeDeliveryError && /unverified_storage_receipt|upstream_409/.test(err.message),
    );
    assert.equal(rx.requests.length, 2);
  } finally {
    await close(rx.server);
  }
});

test('sender: a 202 or replay receipt with a mismatched id or missing stored flag is rejected', async () => {
  const wrongId = 'f'.repeat(64);
  const cases = [
    { status: 202, body: { status: 'accepted', id: wrongId, delivery: 'native' } },
    { status: 202, body: { status: 'accepted', id: wrongId, delivery: 'native', stored: true } },
    { status: 409, body: { error: 'replay', id: wrongId, delivery: 'native' } },
    { status: 409, body: { error: 'replay', id: wrongId, delivery: 'native', stored: true } },
    { status: 409, body: { error: 'replay', delivery: 'native', stored: true } },
  ];
  for (const c of cases) {
    const rx = await fakeReceiver((req, res) => json(res, c.status, c.body));
    try {
      await assert.rejects(
        deliverNative({ route: routeFor(rx.url), message, attempts: 1, sleep: async () => {} }),
        (err) => err instanceof NativeDeliveryError && /unverified_storage_receipt/.test(err.message),
        `case ${JSON.stringify(c.body)}`,
      );
      assert.equal(rx.requests.length, 1);
    } finally {
      await close(rx.server);
    }
  }
});

test('sender: accepts only a matching message-bound storage acknowledgment (202 and duplicate 409)', async () => {
  const accepted = await fakeReceiver((req, res, raw) => json(res, 202, {
    status: 'accepted', id: sha256(raw), delivery: 'native', stored: true,
  }));
  try {
    const result = await deliverNative({ route: routeFor(accepted.url), message, attempts: 1, sleep: async () => {} });
    assert.equal(result.ok, true);
    assert.equal(result.duplicate, false);
    assert.equal(result.id, sha256(accepted.requests[0].raw));
  } finally {
    await close(accepted.server);
  }

  const duplicate = await fakeReceiver((req, res, raw) => json(res, 409, {
    error: 'replay', id: sha256(raw), delivery: 'native', stored: true,
  }));
  try {
    const result = await deliverNative({ route: routeFor(duplicate.url), message, attempts: 1, sleep: async () => {} });
    assert.equal(result.ok, true);
    assert.equal(result.duplicate, true);
    assert.equal(result.id, sha256(duplicate.requests[0].raw));
  } finally {
    await close(duplicate.server);
  }
});

test('sender: a redirect is not followed to a receiver that would mint a receipt', async () => {
  const rx = await fakeReceiver((req, res) => {
    if (req.url === '/v1/deliver') return json(res, 302, { error: 'moved' }, { location: '/accept' });
    return json(res, 202, { status: 'accepted', id: 'f'.repeat(64), delivery: 'native', stored: true });
  });
  try {
    await assert.rejects(
      deliverNative({ route: routeFor(rx.url), message, attempts: 1, sleep: async () => {} }),
      NativeDeliveryError,
    );
    assert.equal(rx.requests.length, 1);
    assert.deepEqual(rx.requests.map((r) => r.url), ['/v1/deliver']);
  } finally {
    await close(rx.server);
  }
});

test('receiver: inbound kill switch refuses /v1/deliver and writes nothing to the mailbox', async () => {
  const pair = await startPair({ killSwitchFile: 'KILL' });
  try {
    const first = await postSigned(pair.b.url, payload(), { secret: B_SECRET, path: '/v1/deliver' });
    assert.equal(first.status, 202);
    assert.equal(first.json.stored, true);

    writeFileSync(pair.killFile, '1');
    const during = await postSigned(pair.b.url, payload(), { secret: B_SECRET, path: '/v1/deliver' });
    assert.equal(during.status, 503);
    assert.equal(during.json.error, 'relay_disabled');
    assert.equal(readdirSync(`${pair.dirB}-mailbox`).filter((f) => f.endsWith('.json')).length, 1);

    rmSync(pair.killFile);
    const after = await postSigned(pair.b.url, payload(), { secret: B_SECRET, path: '/v1/deliver' });
    assert.equal(after.status, 202);
    assert.equal(after.json.stored, true);
  } finally {
    await pair.close();
  }
});

test('receiver: a replay acknowledgment requires a matching stored record; tamper fails closed', async () => {
  const pair = await startPair();
  try {
    const body = payload();
    const first = await postSigned(pair.b.url, body, { secret: B_SECRET, path: '/v1/deliver' });
    assert.equal(first.status, 202);
    assert.equal(first.json.stored, true);
    const file = join(`${pair.dirB}-mailbox`, `${first.json.id}.json`);
    const original = readFileSync(file, 'utf8');

    writeFileSync(file, JSON.stringify({ ...JSON.parse(original), text: 'tampered' }, null, 2));
    const replay = await fetch(`${pair.b.url}/v1/deliver`, {
      method: 'POST',
      headers: { 'content-type': 'application/json', 'x-aift-signature': first.sig },
      body: first.raw,
    });
    assert.equal(replay.status, 409);
    const rj = await replay.json();
    assert.equal(rj.error, 'replay');
    assert.notEqual(rj.stored, true, 'a mismatched stored record must not be acknowledged');

    const fresh = await postSigned(pair.b.url, body, { secret: B_SECRET, path: '/v1/deliver', t: Math.floor(Date.now() / 1000) + 5 });
    assert.equal(fresh.status, 503);
    assert.equal(fresh.json.error, 'mailbox_integrity');

    writeFileSync(file, original);
    const restored = await postSigned(pair.b.url, body, { secret: B_SECRET, path: '/v1/deliver', t: Math.floor(Date.now() / 1000) + 6 });
    assert.equal(restored.status, 409);
    assert.equal(restored.json.error, 'replay');
    assert.equal(restored.json.stored, true);
  } finally {
    await pair.close();
  }
});

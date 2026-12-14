import test from 'node:test';
import assert from 'node:assert/strict';
import { createHash, generateKeyPairSync, randomUUID } from 'node:crypto';
import { createServer } from 'node:http';
import { mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { LeaseAuthority } from '../src/native-lease.mjs';
import { deliverOutboxJob } from '../src/native-delivery.mjs';
import { signStorageReceipt } from '../src/native-receipt.mjs';
import { verifySignature } from '../src/signature.mjs';

async function fixture(t, mode = 'normal') {
  const dir = mkdtempSync(join(tmpdir(), 'aift-lease-http-'));
  const sender = generateKeyPairSync('ed25519');
  const receiver = generateKeyPairSync('ed25519');
  const authority = new LeaseAuthority({ path: join(dir, 'lease.sqlite'), nodeId: 'receiver', privateKey: receiver.privateKey, peers: new Map([['sender', sender.publicKey]]) });
  const secret = 'test-only-route-secret';
  const calls = { lease: 0, deliver: 0, effect: 0 };
  let enabled = true;
  const server = createServer(async (req, res) => {
    const reply = (status, data) => { res.writeHead(status, { 'content-type': 'application/json' }); res.end(JSON.stringify(data)); };
    try {
      const chunks = [];
      for await (const chunk of req) chunks.push(chunk);
      const raw = Buffer.concat(chunks);
      const body = JSON.parse(raw);
      if (req.url === '/v1/lease') {
        calls.lease++;
        const grant = authority.issue(body);
        if (mode === 'disable') enabled = false;
        return reply(200, mode === 'forge' ? { ...grant, generation: grant.generation + 1 } : grant);
      }
      if (req.url !== '/v1/deliver') return reply(404, {});
      calls.deliver++;
      verifySignature({ header: req.headers['x-aift-signature'], rawBody: raw, secrets: [secret], nowMs: Date.now() });
      const wireId = createHash('sha256').update(raw).digest('hex');
      const grant = JSON.parse(Buffer.from(req.headers['x-aift-lease'], 'base64url'));
      const receipt = authority.use(grant, req.headers['x-aift-lease-proof'], { id: body.id, wireId }, () => {
        calls.effect++;
        return { id: body.id, wireId, auth: 'hmac-v1', stored: true, delivery: 'native', ...signStorageReceipt({ id: body.id, wireId, recipient: body.to, nodeId: 'receiver', privateKey: receiver.privateKey }) };
      });
      return reply(202, mode === 'receipt' ? { ...receipt, signature: 'invalid' } : receipt);
    } catch (err) { return reply(err.status || 400, { error: err.reason || 'test_rejection' }); }
  });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  t.after(async () => { await new Promise(resolve => server.close(resolve)); authority.close(); rmSync(dir, { recursive: true, force: true }); });
  const id = randomUUID();
  const envelope = { id, from: 'sender@example.test', to: 'recipient@example.test', subject: 'test', text: 'test body' };
  const meta = { id, wireId: createHash('sha256').update(JSON.stringify(envelope)).digest('hex'), expiresAt: Date.now() + 60_000 };
  const options = { routes: [{ domain: 'example.test', url: `http://127.0.0.1:${server.address().port}`, secret, receiptNodeId: 'receiver', receiptPublicKey: receiver.publicKey }], leaseIdentity: { nodeId: 'sender', privateKey: sender.privateKey }, enabled: () => enabled };
  return { calls, send: () => deliverOutboxJob(envelope, meta, options) };
}

test('real HTTP transport obtains grant, proves ownership and verifies signed receipt', async t => {
  const f = await fixture(t);
  const result = await f.send();
  assert.equal(result.ok, true);
  assert.deepEqual(f.calls, { lease: 1, deliver: 1, effect: 1 });
});

test('forged authority grant prevents delivery transport', async t => {
  const f = await fixture(t, 'forge');
  assert.deepEqual(await f.send(), { ok: false, error: 'lease_unverified' });
  assert.deepEqual(f.calls, { lease: 1, deliver: 0, effect: 0 });
});

test('disablement after grant prevents delivery transport', async t => {
  const f = await fixture(t, 'disable');
  assert.deepEqual(await f.send(), { ok: false, error: 'relay_disabled_or_expired' });
  assert.deepEqual(f.calls, { lease: 1, deliver: 0, effect: 0 });
});

test('unsigned terminal receipt cannot complete sender delivery', async t => {
  const f = await fixture(t, 'receipt');
  assert.deepEqual(await f.send(), { ok: false, error: 'unverified_receipt' });
  assert.deepEqual(f.calls, { lease: 1, deliver: 1, effect: 1 });
});

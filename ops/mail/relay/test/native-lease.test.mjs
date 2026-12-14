import test from 'node:test';
import assert from 'node:assert/strict';
import { generateKeyPairSync, randomUUID } from 'node:crypto';
import { mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { LeaseAuthority, makeLeaseRequest, verifyLeaseGrant, makeLeaseProof, MAIL_LEASE_MS } from '../src/native-lease.mjs';

function fixture(t, options = {}) {
  const dir = mkdtempSync(join(tmpdir(), 'aift-lease-'));
  const receiver = generateKeyPairSync('ed25519');
  const sender = generateKeyPairSync('ed25519');
  const other = generateKeyPairSync('ed25519');
  let clock = 1_000_000;
  const now = () => clock;
  const id = randomUUID(), wireId = 'a'.repeat(64);
  const config = { path: join(dir, 'leases.sqlite'), nodeId: 'receiver', privateKey: receiver.privateKey, peers: new Map([['sender', sender.publicKey], ['other', other.publicKey]]), now, ...options };
  let authority = new LeaseAuthority(config);
  t.after(() => { authority.close(); rmSync(dir, { recursive: true, force: true }); });
  return { receiver, sender, other, now, advance: ms => { clock += ms; }, id, wireId,
    get authority() { return authority; }, restart() { authority.close(); authority = new LeaseAuthority(config); },
    request: (changes = {}) => makeLeaseRequest({ sender: 'sender', receiver: 'receiver', id, wireId, privateKey: sender.privateKey, now: now(), ...changes }),
    use: (g, effect = () => 'stored', proof = makeLeaseProof(g, sender.privateKey), binding = { id, wireId }) => authority.use(g, proof, binding, effect),
  };
}

test('signed grant binds exact request and permits a synchronous durable effect', t => {
  const f = fixture(t), r = f.request(), g = f.authority.issue(r);
  assert.equal(g.generation, 1);
  assert.equal(g.expiresAt - g.issuedAt, MAIL_LEASE_MS);
  assert.equal(verifyLeaseGrant(g, { request: r, publicKey: f.receiver.publicKey, now: f.now() }), true);
  assert.equal(f.use(g), 'stored');
  assert.deepEqual(f.authority.issue(r), g);
  assert.throws(() => f.authority.issue(f.request()), /lease_busy/);
});

test('expiry and durable generation supersede old worker after restart', t => {
  const f = fixture(t), first = f.authority.issue(f.request());
  f.restart();
  assert.throws(() => f.authority.issue(f.request()), /lease_busy/);
  f.advance(MAIL_LEASE_MS);
  assert.throws(() => f.use(first, () => assert.fail('expired effect')), /lease_expired/);
  const second = f.authority.issue(f.request());
  assert.equal(second.generation, 2);
  f.restart();
  assert.throws(() => f.use(first, () => assert.fail('stale effect')), /lease_fenced/);
  assert.equal(f.use(second), 'stored');
});

test('untrusted request, substituted body, forged grant and wrong proof fail closed', t => {
  const f = fixture(t), r = f.request(), g = f.authority.issue(r);
  assert.throws(() => f.authority.issue(f.request({ privateKey: f.other.privateKey })), /lease_request_auth/);
  assert.throws(() => f.authority.issue(f.request({ receiver: 'different-node' })), /lease_request_auth/);
  assert.equal(verifyLeaseGrant({ ...g, generation: 2 }, { request: r, publicKey: f.receiver.publicKey, now: f.now() }), false);
  assert.throws(() => f.use(g, () => assert.fail('wrong signer'), makeLeaseProof(g, f.other.privateKey)), /lease_use_auth/);
  assert.throws(() => f.use(g, () => assert.fail('changed body'), undefined, { id: f.id, wireId: 'b'.repeat(64) }), /lease_use_auth/);
  const forged = { ...g, expiresAt: g.expiresAt + 1 };
  assert.throws(() => f.use(forged, () => assert.fail('forged grant')), /lease_fenced/);
});

test('message identity is permanently bound to original sender and digest', t => {
  const f = fixture(t); f.authority.issue(f.request()); f.advance(MAIL_LEASE_MS);
  assert.throws(() => f.authority.issue(f.request({ wireId: 'b'.repeat(64) })), /lease_identity_conflict/);
  assert.throws(() => f.authority.issue(f.request({ sender: 'other', privateKey: f.other.privateKey })), /lease_identity_conflict/);
});

test('authority fails closed on clock rollback, stale requests and record capacity', t => {
  const f = fixture(t, { maxRecords: 1 }), r = f.request(); f.authority.issue(r);
  f.advance(20_000);
  assert.throws(() => f.authority.issue(r), /lease_request_stale/);
  assert.throws(() => f.authority.issue(f.request({ id: randomUUID() })), /lease_capacity/);
  // A rejected request must still advance the durable clock watermark.
  f.advance(-1);
  assert.throws(() => f.authority.issue(f.request()), /lease_clock_rollback/);
});

test('failed effect is retryable and async callbacks are not accepted', t => {
  const f = fixture(t), g = f.authority.issue(f.request());
  assert.throws(() => f.use(g, () => { throw new Error('storage failure'); }), /storage failure/);
  assert.throws(() => f.use(g, async () => assert.fail('async effect')), /synchronous/);
  assert.equal(f.use(g), 'stored');
});

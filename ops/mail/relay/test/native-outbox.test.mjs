import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdtempSync, readFileSync, writeFileSync, readdirSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { randomBytes, randomUUID } from 'node:crypto';
import { spawn } from 'node:child_process';
import { once } from 'node:events';
import { NativeOutbox } from '../src/native-outbox.mjs';

function setup(t, options = {}) {
  const root = mkdtempSync(join(tmpdir(), 'aift-outbox-test-'));
  t.after(() => rmSync(root, { recursive: true, force: true }));
  const dir = join(root, 'queue'), key = randomBytes(32);
  let time = 1000000;
  const now = () => time;
  const reopen = () => new NativeOutbox({ dir, key, now, ...options });
  return { dir, key, reopen, advance: ms => { time += ms; }, message: {
    from: 'sender@example.test', to: 'recipient@example.test', subject: 'private subject', text: 'private message body', expiresAt: time + 60000,
  }};
}

const boundReceipt = (job, extra = {}) => ({ ok: true, id: job.id, wireId: job.wireId, node: 'node-b', auth: 'hmac-v1', ...extra });
const accept = async (envelope, meta) => ({ ok: true, id: meta.id, wireId: meta.wireId, node: 'node-b', auth: 'hmac-v1' });

test('encrypted record survives restart and retries original message after failure', async t => {
  const f = setup(t);
  let q = f.reopen();
  const job = q.enqueue(f.message);
  const path = join(f.dir, job.id + '.json');
  const disk = readFileSync(path, 'utf8');
  for (const secret of [f.message.to, f.message.subject, f.message.text]) assert.ok(!disk.includes(secret));
  const failed = await q.drainOnce({ deliver: async () => { throw new Error('offline'); } });
  assert.equal(failed.attempted, 1);
  assert.equal(q.get(job.id).state, 'queued');
  q = f.reopen();
  assert.deepEqual(q.get(job.id).envelope, job.envelope);
  f.advance(1000);
  const done = await q.drainOnce({ deliver: async (envelope, meta) => {
    assert.deepEqual(envelope, job.envelope);
    assert.equal(meta.id, job.id);
    return boundReceipt(job);
  }});
  assert.equal(done.delivered, 1);
  const terminal = f.reopen().get(job.id);
  assert.equal(terminal.state, 'delivered');
  assert.equal(terminal.receipt.id, job.id);
  assert.equal(terminal.receipt.wireId, job.wireId);
  assert.equal(terminal.receipt.node, 'node-b');
  assert.equal((await q.drainOnce({ deliver: async () => assert.fail('redelivery') })).attempted, 0);
});

test('mismatched receipt cannot finish job and disabled worker cannot transmit', async t => {
  const f = setup(t), q = f.reopen(), job = q.enqueue(f.message);
  const r = await q.drainOnce({ enabled: () => false, deliver: async () => assert.fail('disabled') });
  assert.equal(r.attempted, 0);
  const mismatch = await q.drainOnce({ deliver: async () => ({ ok: true, id: 'unrelated' }) });
  assert.equal(mismatch.delivered, 0);
  assert.equal(q.get(job.id).state, 'queued');
  const wrongDigest = await q.drainOnce({ deliver: async () => ({ ok: true, id: job.id, wireId: 'f'.repeat(64) }) });
  assert.equal(wrongDigest.delivered, 0);
  assert.equal(q.get(job.id).state, 'queued');
});

test('expired messages are never transmitted', async t => {
  const f = setup(t), q = f.reopen(), job = q.enqueue(f.message);
  f.advance(60000);
  const r = await q.drainOnce({ deliver: async () => assert.fail('expired') });
  assert.equal(r.expired, 1);
  assert.equal(f.reopen().get(job.id).state, 'expired');
});

test('wrong key and modified ciphertext fail closed', t => {
  const f = setup(t), q = f.reopen(), job = q.enqueue(f.message);
  assert.throws(() => new NativeOutbox({ dir: f.dir, key: randomBytes(32) }).get(job.id));
  const path = join(f.dir, job.id + '.json');
  const box = JSON.parse(readFileSync(path, 'utf8'));
  const bytes = Buffer.from(box.data, 'base64'); bytes[0] ^= 1;
  box.data = bytes.toString('base64'); writeFileSync(path, JSON.stringify(box));
  assert.throws(() => q.get(job.id));
});

test('stable enqueue id detects conflicts and record quota is bounded', t => {
  const f = setup(t, { maxRecords: 1 }), q = f.reopen(), id = randomUUID();
  const job = q.enqueue({ ...f.message, id });
  assert.deepEqual(q.enqueue({ ...f.message, id }), job);
  assert.throws(() => q.enqueue({ ...f.message, id, subject: 'changed' }), /conflict/);
  assert.throws(() => q.enqueue(f.message), /capacity/);
  assert.equal(readdirSync(f.dir).filter(name => name.endsWith('.json')).length, 1);
});

test('receipt must bind the logical id and content digest', async t => {
  const f = setup(t), q = f.reopen(), job = q.enqueue(f.message);
  const wrongId = await q.drainOnce({ deliver: async () => ({ ok: true, id: 'f'.repeat(64), wireId: job.wireId }) });
  assert.equal(wrongId.delivered, 0);
  assert.equal(q.get(job.id).state, 'queued');
  const wrongWire = await q.drainOnce({ deliver: async () => ({ ok: true, id: job.id, wireId: 'e'.repeat(64) }) });
  assert.equal(wrongWire.delivered, 0);
  assert.equal(q.get(job.id).state, 'queued');
  f.advance(2000);
  const ok = await q.drainOnce({ deliver: async () => boundReceipt(job) });
  assert.equal(ok.delivered, 1);
  assert.equal(f.reopen().get(job.id).receipt.id, job.id);
  assert.equal(f.reopen().get(job.id).receipt.wireId, job.wireId);
});

test('corrupted record fails closed without blocking unrelated valid messages', async t => {
  const f = setup(t), q = f.reopen();
  const good1 = q.enqueue(f.message);
  const bad = q.enqueue({ ...f.message, subject: 'corrupted subject', text: 'corrupted body' });
  const good2 = q.enqueue({ ...f.message, subject: 'valid subject', text: 'valid body' });
  const path = join(f.dir, bad.id + '.json');
  const box = JSON.parse(readFileSync(path, 'utf8'));
  const bytes = Buffer.from(box.data, 'base64'); bytes[0] ^= 1;
  box.data = bytes.toString('base64'); writeFileSync(path, JSON.stringify(box));

  const first = await q.drainOnce({ deliver: accept });
  assert.equal(first.blocked, 1);
  assert.equal(first.delivered, 2);
  assert.equal(f.reopen().get(good1.id).state, 'delivered');
  assert.equal(f.reopen().get(good2.id).state, 'delivered');
  assert.throws(() => f.reopen().get(bad.id));

  // A later drain still makes progress on valid records.
  const good3 = q.enqueue({ ...f.message, subject: 'another valid', text: 'another body' });
  const second = await q.drainOnce({ deliver: accept });
  assert.equal(second.delivered, 1);
  assert.equal(f.reopen().get(good3.id).state, 'delivered');
});

test('cleanup removes terminal records after retention and is idempotent', async t => {
  const f = setup(t), q = f.reopen();
  const done = q.enqueue(f.message);
  const queued = q.enqueue({ ...f.message, subject: 'queued subject', text: 'queued body' });
  await q.drainOnce({ deliver: accept, onlyId: done.id });
  f.advance(8 * 24 * 60 * 60 * 1000);
  assert.equal(q.cleanup(), 1);
  assert.equal(q.cleanup(), 0);
  assert.equal(f.reopen().get(queued.id).state, 'queued');
});

test('concurrent drains are serialized by the outbox lock', async t => {
  const f = setup(t), q1 = f.reopen(), q2 = f.reopen();
  const job = q1.enqueue(f.message);
  let calls = 0;
  const deliver = async (envelope, meta) => { calls += 1; await new Promise(r => setTimeout(r, 150)); return boundReceipt({ id: meta.id, wireId: meta.wireId }); };
  const [a, b] = await Promise.all([q1.drainOnce({ deliver }), q2.drainOnce({ deliver })]);
  assert.equal(calls, 1);
  assert.equal(a.delivered + b.delivered, 1);
  assert.equal(a.locked || b.locked, true);
  assert.equal(f.reopen().get(job.id).state, 'delivered');
});

test('disablement between queued jobs prevents next transport', async t => {
  const f = setup(t), q = f.reopen();
  q.enqueue(f.message); q.enqueue({ ...f.message, subject: 'second job' });
  let enabled = true, calls = 0;
  const result = await q.drainOnce({ enabled: () => enabled, deliver: async (envelope, meta) => {
    calls++; enabled = false; return accept(envelope, meta);
  } });
  assert.equal(calls, 1);
  assert.equal(result.delivered, 1);
  assert.equal(q.ids().map(id => q.get(id)).filter(x => x.state === 'queued').length, 1);
  assert.equal((await q.drainOnce({ enabled: () => false, deliver: accept })).attempted, 0);
  assert.equal((await q.drainOnce({ enabled: () => true, deliver: accept })).delivered, 1);
});

const moduleURL = new URL('../src/native-outbox.mjs', import.meta.url).href;
function childQueue(f, code, options = {}) {
  const source = `
    import { NativeOutbox } from ${JSON.stringify(moduleURL)};
    const q = new NativeOutbox({ dir: ${JSON.stringify(f.dir)}, key: Buffer.from(${JSON.stringify(f.key.toString('hex'))}, 'hex'), now: () => 1000000, ...${JSON.stringify(options)} });
    const message = ${JSON.stringify(f.message)};
    ${code}
  `;
  return spawn(process.execPath, ['--input-type=module', '-e', source], { stdio: ['ignore', 'pipe', 'pipe'] });
}

test('live process owns drain exclusively; SIGKILL releases lock without stealing; admission remains available', { timeout: 10000 }, async t => {
  const f = setup(t), q = f.reopen();
  const job = q.enqueue(f.message);
  const child = childQueue(f, "await q.drainOnce({ deliver: async () => { console.log('locked'); await new Promise(() => setInterval(() => {}, 1000)); } });");
  const exited = once(child, 'exit');
  t.after(async () => { if (child.exitCode === null && child.signalCode === null) child.kill('SIGKILL'); await exited; });
  const [data] = await Promise.race([once(child.stdout, 'data'), exited.then(() => { throw new Error('worker exited before lock'); })]);
  assert.match(String(data), /locked/);
  // A second connection in this process must not disturb the other process.
  // Advance beyond the child's persisted backoff: a broken lock must not
  // appear to pass merely because no record is eligible for delivery yet.
  f.advance(1000);
  let concurrentCalls = 0;
  const rejectConcurrent = async () => { concurrentCalls++; throw new Error('concurrent delivery'); };
  assert.equal((await q.drainOnce({ deliver: rejectConcurrent })).locked, true);
  assert.equal((await f.reopen().drainOnce({ deliver: rejectConcurrent })).locked, true);
  assert.equal(concurrentCalls,0);
  const other = q.enqueue({ ...f.message, subject: 'admitted during transport' });
  child.kill('SIGKILL');
  await exited;
  f.advance(2000);
  const done = await q.drainOnce({ deliver: accept });
  assert.equal(done.delivered, 2);
  assert.equal(q.get(job.id).state, 'delivered');
  assert.equal(q.get(other.id).state, 'delivered');
});

test('parallel processes cannot exceed the encrypted queue record quota', { timeout: 10000 }, async t => {
  const f = setup(t, { maxRecords: 1 });
  const q = f.reopen();
  const children = Array.from({ length: 6 }, () => childQueue(f, "try { q.enqueue(message); process.exitCode = 0; } catch (err) { if (!/capacity exhausted/.test(err.message)) throw err; process.exitCode = 2; }", { maxRecords: 1 }));
  const exits = children.map(child => once(child, 'exit'));
  t.after(async () => { for (const child of children) if (child.exitCode === null && child.signalCode === null) child.kill('SIGKILL'); await Promise.all(exits); });
  const statuses = (await Promise.all(exits)).map(([code, signal]) => { assert.equal(signal, null); return code; });
  assert.equal(statuses.filter(code => code === 0).length, 1);
  assert.equal(statuses.filter(code => code === 2).length, 5);
  assert.equal(q.ids().length, 1);
});

test('legacy timestamp lock refuses online mixed-version migration', t => {
  const f = setup(t); f.reopen();
  writeFileSync(join(f.dir, '.lock'), '{}', { mode: 0o600 });
  assert.throws(() => f.reopen(), /offline migration/);
});

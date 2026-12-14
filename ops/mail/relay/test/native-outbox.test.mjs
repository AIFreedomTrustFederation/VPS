import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdtempSync, readFileSync, writeFileSync, readdirSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { randomBytes, randomUUID } from 'node:crypto';
import { NativeOutbox } from '../src/native-outbox.mjs';

function setup(t, options = {}) {
  const root = mkdtempSync(join(tmpdir(), 'aift-outbox-test-'));
  t.after(() => rmSync(root, { recursive:true, force:true }));
  const dir = join(root, 'queue'), key = randomBytes(32);
  let time = 1000000;
  const now = () => time;
  const reopen = () => new NativeOutbox({ dir, key, now, ...options });
  return { dir, key, reopen, advance: ms => { time += ms; }, message: {
    from:'sender@example.test', to:'recipient@example.test', subject:'private subject', text:'private message body', expiresAt:time + 60000,
  }};
}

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
    return { ok:true, id:job.wireId };
  }});
  assert.equal(done.delivered, 1);
  assert.equal(f.reopen().get(job.id).state, 'delivered');
  assert.equal((await q.drainOnce({ deliver: async () => assert.fail('redelivery') })).attempted, 0);
});

test('mismatched receipt cannot finish job and disabled worker cannot transmit', async t => {
  const f = setup(t), q = f.reopen(), job = q.enqueue(f.message);
  const r = await q.drainOnce({ enabled: () => false, deliver: async () => assert.fail('disabled') });
  assert.equal(r.attempted, 0);
  const mismatch = await q.drainOnce({ deliver: async () => ({ok:true,id:'unrelated'}) });
  assert.equal(mismatch.delivered, 0);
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
  assert.throws(() => new NativeOutbox({ dir:f.dir, key:randomBytes(32) }).get(job.id));
  const path = join(f.dir, job.id + '.json');
  const box = JSON.parse(readFileSync(path, 'utf8'));
  const bytes = Buffer.from(box.data, 'base64'); bytes[0] ^= 1;
  box.data = bytes.toString('base64'); writeFileSync(path, JSON.stringify(box));
  assert.throws(() => q.get(job.id));
});

test('stable enqueue id detects conflicts and record quota is bounded', t => {
  const f = setup(t, {maxRecords:1}), q = f.reopen(), id = randomUUID();
  const job = q.enqueue({...f.message,id});
  assert.deepEqual(q.enqueue({...f.message,id}),job);
  assert.throws(() => q.enqueue({...f.message,id,subject:'changed'}), /conflict/);
  assert.throws(() => q.enqueue(f.message), /capacity/);
  assert.equal(readdirSync(f.dir).length,1);
});

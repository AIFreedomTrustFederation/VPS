import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdtempSync, readdirSync, rmSync, readFileSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { randomUUID, randomBytes } from 'node:crypto';
import { MailboxStore } from '../src/mailbox.mjs';
test('receiver commit preserves first record and leaves no temporary files', t => {
  const root = mkdtempSync(join(tmpdir(), 'aift-mailbox-durable-'));
  t.after(() => rmSync(root, {recursive:true,force:true}));
  const dir = join(root,'mailbox'), id = randomUUID();
  const original = {id, text:'original',receivedAt:Date.now()};
  assert.deepEqual(new MailboxStore({dir}).put(id,original),{duplicate:false,id});
  assert.deepEqual(new MailboxStore({dir}).put(id,{...original,text:'conflicting'}),{duplicate:true,id});
  assert.deepEqual(new MailboxStore({dir}).get(id),original);
  assert.deepEqual(readdirSync(dir),[id+'.json']);
});

test('encrypted receiving storage persists, rejects wrong key and fails closed on tampering', t => {
  const root = mkdtempSync(join(tmpdir(), 'aift-mailbox-encrypted-'));
  t.after(() => rmSync(root, {recursive:true,force:true}));
  const dir = join(root,'mailbox'), id = randomUUID(), key = randomBytes(32);
  const record = {id, to:'recipient@example.test', text:'private message body', receivedAt:Date.now()};
  new MailboxStore({dir,key}).put(id,record);
  const path = join(dir,id+'.json');
  const raw = readFileSync(path,'utf8');
  assert.ok(!raw.includes(record.text)); assert.ok(!raw.includes(record.to));
  const restored = new MailboxStore({dir,key});
  assert.deepEqual(restored.get(id),record); assert.deepEqual(restored.list(),[record]);
  assert.throws(() => new MailboxStore({dir}), /downgrade/);
  assert.throws(() => new MailboxStore({dir,key:randomBytes(32)}), /key mismatch/);
  const box = JSON.parse(raw), data = Buffer.from(box.data,'base64');
  data[0] ^= 1; box.data = data.toString('base64'); writeFileSync(path,JSON.stringify(box));
  assert.equal(restored.get(id),null); assert.deepEqual(restored.list(),[]);
});
test('encrypted mode refuses implicit plaintext migration', t => {
  const root = mkdtempSync(join(tmpdir(), 'aift-mailbox-migration-'));
  t.after(() => rmSync(root, {recursive:true,force:true}));
  const dir = join(root,'mailbox'), id = randomUUID();
  new MailboxStore({dir}).put(id,{id,text:'legacy',receivedAt:Date.now()});
  assert.throws(() => new MailboxStore({dir,key:randomBytes(32)}), /migration required/);
});

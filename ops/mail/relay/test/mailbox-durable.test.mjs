import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdtempSync, readdirSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { randomUUID } from 'node:crypto';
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

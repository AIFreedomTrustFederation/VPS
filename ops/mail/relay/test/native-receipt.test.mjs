import test from 'node:test';
import assert from 'node:assert/strict';
import { generateKeyPairSync, randomUUID, createHash } from 'node:crypto';
import { signStorageReceipt, verifyStorageReceipt } from '../src/native-receipt.mjs';
import { deliverOutboxJob } from '../src/native-delivery.mjs';
test('pinned receiver signature binds identity, recipient and exact message digest', async () => {
  const {privateKey,publicKey} = generateKeyPairSync('ed25519');
  const other = generateKeyPairSync('ed25519');
  const envelope = {id:randomUUID(),from:'sender@example.test',to:'recipient@example.test',subject:'test',text:'test body'};
  const meta = {id:envelope.id,wireId:createHash('sha256').update(JSON.stringify(envelope)).digest('hex')};
  const pin = {...meta,recipient:envelope.to,nodeId:'node-b',publicKey};
  const signed = {...meta,stored:true,delivery:'native',auth:'hmac-v1',node:'node-b.example.test',status:'accepted',
    ...signStorageReceipt({...pin,privateKey})};
  assert.equal(verifyStorageReceipt(signed,pin),true);
  for (const change of [{id:randomUUID()},{wireId:'0'.repeat(64)},{nodeId:'other'},{recipient:'other@example.test'},{stored:false},{signature:'a'.repeat(86)}])
    assert.equal(verifyStorageReceipt({...signed,...change},pin),false);
  assert.equal(verifyStorageReceipt(signed,{...pin,publicKey:other.publicKey}),false);
  const routes = [{domain:'example.test',url:'https://node-b.example.test',secret:'test-only-secret',receiptNodeId:'node-b',receiptPublicKey:publicKey}];
  const run = body => deliverOutboxJob(envelope,meta,{routes,fetchImpl:async()=>new Response(JSON.stringify(body),{status:202})});
  assert.equal((await run(signed)).ok,true);
  assert.equal((await run({...signed,signature:undefined})).ok,false);
  assert.equal((await run({...signed,recipient:'other@example.test'})).ok,false);
});

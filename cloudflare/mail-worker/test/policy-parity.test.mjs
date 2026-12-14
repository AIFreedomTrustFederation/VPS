import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import * as worker from '../src/policy.mjs';
import * as relay from '../../../ops/mail/relay/src/policy.mjs';
import { FROM, BASE, LINK, RECIPIENT } from './helpers.mjs';

test('policy.mjs is byte-identical to the relay policy apart from the port header', () => {
  const a = readFileSync(new URL('../src/policy.mjs', import.meta.url), 'utf8');
  const b = readFileSync(new URL('../../../ops/mail/relay/src/policy.mjs', import.meta.url), 'utf8');
  const header = a.split('\n').slice(0, 3).join('\n') + '\n';
  assert.match(header, /^\/\/ PORT of ops\/mail\/relay\/src\/policy\.mjs/);
  assert.equal(a.slice(header.length), b);
});

const sender = { raw: FROM, ...relay.parseFrom(FROM) };
const base = relay.normalizeBaseUrl(BASE);
const good = { from: FROM, to: RECIPIENT, subject: 'Your sign-in link', text: `Open:\n${LINK}\n` };
const cases = {
  good,
  extraField: { ...good, html: '<b>x</b>' },
  twoRecipients: { ...good, to: 'a@example.org, b@example.org' },
  listRecipient: { ...good, to: ['a@example.org'] },
  wrongSender: { ...good, from: 'Evil <evil@example.org>' },
  emptySubject: { ...good, subject: '' },
  newlineSubject: { ...good, subject: 'hi\r\nBcc: x@example.org' },
  html: { ...good, text: `<p>Open</p> ${LINK}` },
  noLink: { ...good, text: 'no link here' },
  offBase: { ...good, text: 'Open https://evil.example.net/login' },
  http: { ...good, text: `Open ${LINK.replace('https', 'http')}` },
  userinfo: { ...good, text: `Open https://user:pw@booksmith.aifreedomtrust.com/auth/x` },
  prefixTrick: { ...good, text: 'Open https://booksmith.aifreedomtrust.com.evil.net/auth/x' },
  scheme: { ...good, text: `Open ${LINK} javascript:alert(1)` },
  threeLinks: { ...good, text: `${LINK} ${LINK}a ${LINK}b` },
  bareDomain: { ...good, text: `${LINK} also evil.com/x` },
  notObject: [],
};

function outcome(mod, payload) {
  try { return { ok: mod.validateMessage(payload, { sender, base }) }; } catch (e) { return { err: e.reason ?? e.message }; }
}

for (const [name, payload] of Object.entries(cases)) {
  test(`parity: ${name}`, () => {
    assert.deepEqual(outcome(worker, payload), outcome(relay, payload));
  });
}

test('parity: the accepted message is normalised and the rejected ones carry a reason', () => {
  assert.equal(outcome(worker, good).ok.to, RECIPIENT);
  for (const name of Object.keys(cases)) if (name !== 'good') assert.ok(outcome(worker, cases[name]).err, name);
});

test('native envelope identity is opt-in; gateway policy remains closed to extra fields', () => {
  const id = 'aabbccdd-1234-4abc-8def-123456789abc';
  for (const mod of [worker, relay]) {
    assert.throws(() => mod.validateMessage({...good,id},{sender,base}), e=>e.reason==='unexpected_field');
    assert.deepEqual(mod.validateMessage({...good,id},{sender,base,allowNativeId:true}), outcome(mod,good).ok);
    assert.throws(() => mod.validateMessage({...good,id:'bad'},{sender,base,allowNativeId:true}), e=>e.reason==='message_id_invalid');
  }
});

test('caller admission identity is opt-in and paired with a signed creation time', () => {
  const requestId='aabbccdd-1234-4abc-8def-123456789abc';
  for (const mod of [worker,relay]) {
    const payload={...good,requestId,requestCreatedAt:123456};
    assert.throws(()=>mod.validateMessage(payload,{sender,base}), e=>e.reason==='unexpected_field');
    assert.deepEqual(mod.validateMessage(payload,{sender,base,allowAdmissionId:true}),outcome(mod,good).ok);
    assert.throws(()=>mod.validateMessage({...good,requestId},{sender,base,allowAdmissionId:true}),e=>e.reason==='admission_id_invalid');
    assert.throws(()=>mod.validateMessage({...good,requestId:'bad',requestCreatedAt:123},{sender,base,allowAdmissionId:true}),e=>e.reason==='admission_id_invalid');
  }
});

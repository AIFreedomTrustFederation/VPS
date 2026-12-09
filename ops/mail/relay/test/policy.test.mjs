import test from 'node:test';
import assert from 'node:assert/strict';
import { validateMessage, normalizeBaseUrl, parseFrom, normalizeRecipient, PolicyViolation } from '../src/policy.mjs';
import { verificationLink, resetLink, emailChangeLink } from './fixtures/gateway/email.mjs';
import { FROM, BASE, gatewayText, token } from './helpers.mjs';

const ctx = { sender: { raw: FROM, ...parseFrom(FROM) }, base: normalizeBaseUrl(BASE) };
const good = (over = {}) => ({ from: FROM, to: 'reader@example.org', subject: 'Confirm your AI Freedom Trust email', text: gatewayText(verificationLink(BASE, token())), ...over });
const rejects = (payload, reason) => assert.throws(() => validateMessage(payload, ctx), (e) => e instanceof PolicyViolation && e.reason === reason);

test('accepts all three gateway link kinds', () => {
  for (const make of [verificationLink, resetLink, emailChangeLink]) {
    const out = validateMessage(good({ text: gatewayText(make(BASE, token())) }), ctx);
    assert.equal(out.to, 'reader@example.org');
  }
});

test('single recipient only', () => {
  rejects(good({ to: ['a@example.org'] }), 'recipient_not_single');
  rejects(good({ to: 'a@example.org,b@example.org' }), 'recipient_not_single');
  rejects(good({ to: 'a@example.org; b@example.org' }), 'recipient_not_single');
  rejects(good({ to: 'a@example.org b@example.org' }), 'recipient_not_single');
  rejects(good({ to: 'not-an-address' }), 'recipient_invalid');
  rejects(good({ to: 'Name <a@example.org>' }), 'recipient_not_single');
});

test('single sender only, byte-identical to MAIL_FROM', () => {
  rejects(good({ from: 'Booksmith AI <attacker@mail.aifreedomtrust.com>' }), 'sender_not_allowed');
  rejects(good({ from: 'no-reply@mail.aifreedomtrust.com' }), 'sender_not_allowed');
  rejects(good({ from: `${FROM} ` }), 'sender_not_allowed');
});

test('link allowlist: only https links under the public base URL', () => {
  const t = token();
  rejects(good({ text: gatewayText(`https://evil.example/login#verify-email=${t}`) }), 'link_not_allowed');
  rejects(good({ text: gatewayText(`http://booksmith.aifreedomtrust.com/login#verify-email=${t}`) }), 'link_not_allowed');
  rejects(good({ text: gatewayText(`https://booksmith.aifreedomtrust.com.evil.example/login#x=${t}`) }), 'link_not_allowed');
  rejects(good({ text: gatewayText(`https://booksmith.aifreedomtrust.com@evil.example/login`) }), 'link_not_allowed');
  rejects(good({ text: gatewayText(`https://user:pw@booksmith.aifreedomtrust.com/login`) }), 'link_not_allowed');
  rejects(good({ text: `${gatewayText(verificationLink(BASE, t))}\nalso see www.evil.example/x` }), 'link_not_allowed');
  rejects(good({ text: `${gatewayText(verificationLink(BASE, t))}\nclick javascript:alert(1)` }), 'link_not_allowed');
  rejects(good({ text: `${gatewayText(verificationLink(BASE, t))}\nvisit evil.com/login` }), 'link_not_allowed');
  rejects(good({ text: 'no link at all' }), 'link_missing');
  const three = [1, 2, 3].map(() => verificationLink(BASE, token())).join('\n');
  rejects(good({ text: three }), 'link_count');
});

test('base URL with a path only allows that path', () => {
  const scoped = { ...ctx, base: normalizeBaseUrl('https://aifreedomtrust.com/app/') };
  assert.doesNotThrow(() => validateMessage(good({ text: gatewayText('https://aifreedomtrust.com/app/login#verify-email=abc') }), scoped));
  assert.throws(() => validateMessage(good({ text: gatewayText('https://aifreedomtrust.com/other/login#verify-email=abc') }), scoped), PolicyViolation);
  assert.throws(() => validateMessage(good({ text: gatewayText('https://aifreedomtrust.com/application/login') }), scoped), PolicyViolation);
});

test('plain text only, bounded subject and body, no header injection', () => {
  rejects(good({ subject: 'Hi\r\nBcc: victim@example.org' }), 'subject_invalid');
  rejects(good({ subject: '' }), 'subject_invalid');
  rejects(good({ subject: 'x'.repeat(161) }), 'subject_invalid');
  rejects(good({ text: `${gatewayText(verificationLink(BASE, token()))}\n<a href="x">y</a>` }), 'text_not_plain');
  rejects(good({ text: `${'x'.repeat(4001)}` }), 'text_invalid');
  rejects(good({ text: `bell\u0007 ${verificationLink(BASE, token())}` }), 'text_invalid');
  rejects(good({ html: '<b>x</b>' }), 'unexpected_field');
  rejects(good({ cc: 'x@example.org' }), 'unexpected_field');
  rejects([], 'body_not_object');
});

test('base URL must be https', () => {
  assert.throws(() => normalizeBaseUrl('http://booksmith.aifreedomtrust.com'));
  assert.throws(() => normalizeBaseUrl('not a url'));
});

test('parseFrom: localhost only with allowLocalhost, and recipients are never relaxed', () => {
  assert.throws(() => parseFrom('no-reply@localhost'), PolicyViolation);
  assert.equal(parseFrom('AI Freedom Trust Federation <no-reply@localhost>', { allowLocalhost: true }).address, 'no-reply@localhost');
  assert.throws(() => parseFrom('a@[127.0.0.1]', { allowLocalhost: true }), PolicyViolation);
  assert.throws(() => parseFrom('a b@localhost', { allowLocalhost: true }), PolicyViolation);
  assert.throws(() => normalizeRecipient('someone@localhost'), PolicyViolation);
});

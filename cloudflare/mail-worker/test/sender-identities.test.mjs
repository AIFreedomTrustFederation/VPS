// Sender identities: default deny, exact match, nothing derived from the payload.
// The same case table runs against the Worker policy and the Node relay policy (parity),
// then end to end through the Worker relay with identities switched on and off.
import test from 'node:test';
import assert from 'node:assert/strict';
import * as worker from '../src/policy.mjs';
import * as relay from '../../../ops/mail/relay/src/policy.mjs';
import { loadConfig } from '../src/config.mjs';
import { makeRelay, signedRequest, goodBody, fakeEmail, baseEnv, HAVE_SQLITE, FROM, BASE, LINK, RECIPIENT } from './helpers.mjs';

const opts = { skip: !HAVE_SQLITE && 'node:sqlite is not available on this Node' };
const D = 'mail.aifreedomtrust.com';
const ALL = ['booksmith', 'hermes', 'mysterion', 'aetherion'];
const keys = Object.fromEntries(ALL.map(k => [k, 'test-only-distinct-sender-key-' + k + '-0123456789']));
const keyEnv = Object.fromEntries(ALL.map(k => ['MAIL_SENDER_HMAC_' + k.toUpperCase(), keys[k]]));
const raw = (key) => worker.SENDER_IDENTITY_TABLE[key] + ' <' + key + '@' + D + '>';
const sender = { raw: FROM, ...worker.parseFrom(FROM) };
const base = worker.normalizeBaseUrl(BASE);
const good = (from) => ({ from, to: RECIPIENT, subject: 'Hello', text: 'Open:\n' + LINK + '\n' });

function outcome(mod, payload, enabled) {
  try {
    const identities = mod.buildSenderIdentities(sender, enabled);
    const out = mod.validateMessage(payload, { sender, base, identities });
    return { ok: out.from.raw };
  } catch (e) { return { err: e.reason ?? e.message }; }
}

test('table: the five known identities on mail.aifreedomtrust.com, each with a display name', () => {
  assert.deepEqual(Object.keys(worker.SENDER_IDENTITY_TABLE).sort(), ['aetherion', 'booksmith', 'hermes', 'mysterion', 'no-reply']);
  assert.equal(worker.SENDER_DOMAIN, D);
  for (const [k, name] of Object.entries(worker.SENDER_IDENTITY_TABLE)) { assert.ok(name.length > 0); assert.equal(/[<>\r\n"]/.test(name), false, k); }
  assert.equal(worker.SENDER_IDENTITY_TABLE['no-reply'], 'AI Freedom Trust Federation');
  assert.deepEqual(worker.SENDER_IDENTITY_TABLE, relay.SENDER_IDENTITY_TABLE);
  assert.throws(() => { worker.SENDER_IDENTITY_TABLE.evil = 'x'; }, TypeError, 'frozen');
});

test('default deny: with no identities enabled only the configured default sender passes', () => {
  assert.equal(outcome(worker, good(FROM), []).ok, FROM);
  for (const k of ALL) assert.equal(outcome(worker, good(raw(k)), []).err, 'sender_not_allowed', k);
});

test('enabled identities pass with their exact canonical string, and only those', () => {
  assert.equal(outcome(worker, good(raw('hermes')), ['hermes']).ok, raw('hermes'));
  assert.equal(outcome(worker, good(raw('booksmith')), ['hermes']).err, 'sender_not_allowed');
  for (const k of ALL) assert.equal(outcome(worker, good(raw(k)), ALL).ok, raw(k), k);
  assert.equal(outcome(worker, good(FROM), ALL).ok, FROM, 'default still allowed');
});

const spoofs = {
  unknownLocal: 'Hermes (AI Freedom Trust Federation) <admin@' + D + '>',
  unknownDomain: 'Hermes (AI Freedom Trust Federation) <hermes@example.org>',
  lookalikeDomain: 'Hermes (AI Freedom Trust Federation) <hermes@' + D + '.evil.net>',
  subdomain: 'Hermes (AI Freedom Trust Federation) <hermes@x.' + D + '>',
  apexDomain: 'Hermes (AI Freedom Trust Federation) <hermes@aifreedomtrust.com>',
  bareAddress: 'hermes@' + D,
  wrongDisplayName: 'Booksmith AI <hermes@' + D + '>',
  federationNameOnOtherAddr: 'AI Freedom Trust Federation <hermes@' + D + '>',
  otherNameOnDefaultAddr: 'Hermes (AI Freedom Trust Federation) <no-reply@' + D + '>',
  noDisplayName: '<hermes@' + D + '>',
  upperCaseAddress: 'Hermes (AI Freedom Trust Federation) <HERMES@' + D + '>',
  upperCaseName: 'HERMES (AI FREEDOM TRUST FEDERATION) <hermes@' + D + '>',
  leadingSpace: ' ' + raw('hermes'),
  trailingSpace: raw('hermes') + ' ',
  trailingNewline: raw('hermes') + '\n',
  tab: 'Hermes (AI Freedom Trust Federation)\t<hermes@' + D + '>',
  doubleSpace: 'Hermes (AI Freedom Trust Federation)  <hermes@' + D + '>',
  noSpaceBeforeAngle: 'Hermes (AI Freedom Trust Federation)<hermes@' + D + '>',
  quotedName: '"Hermes (AI Freedom Trust Federation)" <hermes@' + D + '>',
  nul: raw('hermes') + '\u0000',
  zeroWidth: 'Hermes (AI Freedom Trust Federation) <her\u200bmes@' + D + '>',
  cyrillicE: 'H\u0435rmes (AI Freedom Trust Federation) <hermes@' + D + '>',
  fullwidthAt: 'Hermes (AI Freedom Trust Federation) <hermes\uff20' + D + '>',
  plusTag: 'Hermes (AI Freedom Trust Federation) <hermes+x@' + D + '>',
  headerInjection: raw('hermes') + '\r\nBcc: x@example.org',
  twoAddresses: raw('hermes') + ', ' + raw('booksmith'),
  displayNameInjection: 'Hermes <evil@example.org> <hermes@' + D + '>',
  empty: '',
};
test('spoofing, lookalikes, display-name mismatches and case/whitespace tricks are all refused (even with every identity enabled)', () => {
  for (const [name, from] of Object.entries(spoofs)) {
    for (const enabled of [[], ALL]) {
      const w = outcome(worker, good(from), enabled);
      assert.equal(w.err, 'sender_not_allowed', name);
      assert.deepEqual(outcome(relay, good(from), enabled), w, 'parity: ' + name);
    }
  }
});

test('non-string from values are refused', () => {
  for (const from of [null, undefined, 7, true, {}, [], [raw('hermes')], { raw: raw('hermes') }]) {
    assert.equal(outcome(worker, { ...good('x'), from }, ALL).err, 'sender_not_allowed', JSON.stringify(from));
  }
  const noFrom = good('x'); delete noFrom.from;
  assert.equal(outcome(worker, noFrom, ALL).err, 'sender_not_allowed');
});

test('prototype-key tricks cannot match an identity', () => {
  for (const from of ['__proto__', 'constructor', 'toString', 'hasOwnProperty']) assert.equal(outcome(worker, good(from), ALL).err, 'sender_not_allowed', from);
});

test('an identity does not relax any other rule (recipients, links, fields)', () => {
  const ok = good(raw('hermes'));
  for (const [over, reason] of [
    [{ to: 'a@example.org, b@example.org' }, 'recipient_not_single'],
    [{ text: 'Open https://evil.example.net/x' }, 'link_not_allowed'],
    [{ text: 'no link' }, 'link_missing'],
    [{ html: '<b>x</b>' }, 'unexpected_field'],
    [{ cc: 'a@example.org' }, 'unexpected_field'],
  ]) {
    assert.equal(outcome(worker, { ...ok, ...over }, ALL).err, reason);
  }
});

test('configuration: unknown, duplicate or off-domain identities are errors, not silently ignored', () => {
  assert.deepEqual(worker.parseEnabledIdentities(''), []);
  assert.deepEqual(worker.parseEnabledIdentities(undefined), []);
  assert.deepEqual(worker.parseEnabledIdentities(' booksmith , hermes '), ['booksmith', 'hermes']);
  for (const bad of ['admin', 'Hermes', 'hermes@' + D, 'hermes,hermes', '__proto__', 'constructor', 'booksmith;hermes']) {
    assert.throws(() => worker.parseEnabledIdentities(bad), /MAIL_SENDER_IDENTITIES/, bad);
    assert.throws(() => relay.parseEnabledIdentities(bad), /MAIL_SENDER_IDENTITIES/, 'relay ' + bad);
  }
  const local = { raw: 'no-reply@localhost', name: '', address: 'no-reply@localhost' };
  assert.throws(() => worker.buildSenderIdentities(local, ['hermes']), /require the default sender/);
  assert.throws(() => worker.buildSenderIdentities(sender, ['nope']), /unknown sender identity/);
  // Listing no-reply as an "extra" never replaces the default's configured display name.
  const m = worker.buildSenderIdentities(sender, ['no-reply']);
  assert.equal(m.size, 1);
  assert.equal(m.get(FROM).key, 'default');
  assert.throws(() => loadConfig(baseEnv({ MAIL_SENDER_IDENTITIES: 'evil' })), /MAIL_SENDER_IDENTITIES/);
});

test('Worker end to end: nothing enabled by default, so another identity is 422 and nothing is sent', opts, async () => {
  const ctx = makeRelay();
  const res = await ctx.relay.fetch(await signedRequest(goodBody({ from: raw('hermes') })));
  assert.equal(res.status, 422);
  assert.equal((await res.json()).error, 'sender_not_allowed');
  assert.equal(ctx.email.sent.length, 0);
});

test('Worker end to end: an enabled identity is sent with its own address and display name', opts, async () => {
  const ctx = makeRelay({ env: { MAIL_SENDER_IDENTITIES: 'hermes,booksmith', ...keyEnv } });
  let res = await ctx.relay.fetch(await signedRequest(goodBody({ from: raw('hermes') }), { secret: keys.hermes }));
  assert.equal(res.status, 202);
  assert.deepEqual(ctx.email.sent[0].from, { email: 'hermes@' + D, name: 'Hermes (AI Freedom Trust Federation)' });
  ctx.clock.t += 61000;
  res = await ctx.relay.fetch(await signedRequest(goodBody({ from: raw('booksmith') }), { t: Math.floor(ctx.clock.t / 1000), secret: keys.booksmith }));
  assert.equal(res.status, 202);
  assert.deepEqual(ctx.email.sent[1].from, { email: 'booksmith@' + D, name: 'Booksmith AI' });
  // Not enabled: refused, no third send.
  ctx.clock.t += 61000;
  res = await ctx.relay.fetch(await signedRequest(goodBody({ from: raw('mysterion') }), { t: Math.floor(ctx.clock.t / 1000) }));
  assert.equal(res.status, 422);
  assert.equal(ctx.email.sent.length, 2);
  // The default still goes out as before.
  ctx.clock.t += 61000;
  res = await ctx.relay.fetch(await signedRequest(goodBody(), { t: Math.floor(ctx.clock.t / 1000) }));
  assert.equal(res.status, 202);
  assert.deepEqual(ctx.email.sent[2].from, { email: 'no-reply@' + D, name: 'AI Freedom Trust Federation' });
});

test('Worker end to end: a spoofed From is refused even with every identity enabled, and a refused From is never rate-counted as a send', opts, async () => {
  const ctx = makeRelay({ env: { MAIL_SENDER_IDENTITIES: ALL.join(','), ...keyEnv }, email: fakeEmail() });
  for (const [name, from] of Object.entries(spoofs)) {
    const res = await ctx.relay.fetch(await signedRequest(goodBody({ from }), { raw: JSON.stringify(goodBody({ from })), t: Math.floor(ctx.clock.t / 1000) + (name.length % 5) }));
    assert.ok([409, 422].includes(res.status), name + ' ' + res.status);
    if (res.status === 422) assert.equal((await res.json()).error, 'sender_not_allowed', name);
  }
  assert.equal(ctx.email.sent.length, 0);
  assert.equal(await ctx.relay.store.sentToday(ctx.clock.t), 0);
});


test('enabled identities require separate secrets; shared or repeated keys are refused', () => {
  assert.throws(() => loadConfig(baseEnv({ MAIL_SENDER_IDENTITIES: 'hermes' })), /MAIL_SENDER_HMAC_HERMES/);
  assert.throws(() => loadConfig(baseEnv({ MAIL_SENDER_IDENTITIES: 'hermes', MAIL_SENDER_HMAC_HERMES: baseEnv().MAIL_RELAY_HMAC_SECRET })), /distinct/);
  assert.throws(() => loadConfig(baseEnv({ MAIL_SENDER_IDENTITIES: 'hermes,booksmith', MAIL_SENDER_HMAC_HERMES: keys.hermes, MAIL_SENDER_HMAC_BOOKSMITH: keys.hermes })), /distinct/);
});
test('Worker rejects default key impersonation and cross-sender key reuse before delivery', opts, async () => {
  const ctx = makeRelay({ env: { MAIL_SENDER_IDENTITIES: 'hermes,booksmith', ...keyEnv } });
  for (const [from, secret] of [[raw('hermes'), undefined], [raw('booksmith'), keys.hermes], [FROM, keys.hermes]]) {
    const r = await ctx.relay.fetch(await signedRequest(goodBody({ from }), { secret }));
    assert.equal(r.status, 401);
  }
  assert.equal(ctx.email.sent.length, 0);
  assert.equal(await ctx.relay.store.sentToday(ctx.clock.t), 0);
  assert.equal((await ctx.relay.fetch(await signedRequest(goodBody({ from: raw('hermes') }), { secret: keys.hermes }))).status, 202);
});

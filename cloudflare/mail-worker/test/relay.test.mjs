import test from 'node:test';
import assert from 'node:assert/strict';
import { makeRelay, signedRequest, goodBody, fakeEmail, HAVE_SQLITE, FROM, LINK, RECIPIENT, SECRET, NEXT_SECRET, NOW } from './helpers.mjs';

const opts = { skip: !HAVE_SQLITE && 'node:sqlite is not available on this Node' };
const call = async (ctx, body, o) => {
  const res = await ctx.relay.fetch(await signedRequest(body, o));
  return { status: res.status, body: await res.json() };
};

test('happy path: 202, one plain-text send from the fixed sender, nothing else', opts, async () => {
  const ctx = makeRelay();
  const r = await call(ctx, goodBody());
  assert.equal(r.status, 202);
  assert.equal(r.body.status, 'accepted');
  assert.equal(ctx.email.sent.length, 1);
  const m = ctx.email.sent[0];
  assert.deepEqual(m.from, { email: 'no-reply@mail.aifreedomtrust.com', name: 'AI Freedom Trust Federation' });
  assert.equal(m.to, RECIPIENT);
  assert.equal(m.subject, 'Your sign-in link');
  assert.ok(m.text.includes(LINK));
  assert.equal('html' in m, false, 'plain text only');
  assert.deepEqual(Object.keys(m).sort(), ['from', 'subject', 'text', 'to']);
  assert.equal(await ctx.relay.store.sentToday(NOW), 1);
  assert.equal((await ctx.relay.store.counters()).queued, 1);
});

test('sender without a display name is sent as a plain string', opts, async () => {
  const ctx = makeRelay({ env: { MAIL_FROM: 'no-reply@mail.aifreedomtrust.com' } });
  const r = await call(ctx, goodBody({ from: 'no-reply@mail.aifreedomtrust.com' }));
  assert.equal(r.status, 202);
  assert.equal(ctx.email.sent[0].from, 'no-reply@mail.aifreedomtrust.com');
});

test('bad signature 401, stale 401, missing 401, none of them send', opts, async () => {
  const ctx = makeRelay();
  assert.equal((await call(ctx, goodBody(), { secret: 'wrong-secret-0123456789abcdef-wrong0' })).status, 401);
  assert.equal((await call(ctx, goodBody(), { t: Math.floor(NOW / 1000) - 400 })).body.error, 'signature_stale');
  const res = await ctx.relay.fetch(new Request('https://mail.example.test/v1/send', { method: 'POST', headers: { 'content-type': 'application/json' }, body: '{}' }));
  assert.equal(res.status, 401);
  assert.equal(ctx.email.sent.length, 0);
  assert.equal((await ctx.relay.store.counters()).rejected_signature, 3);
});

test('replay of an accepted request is 409 and sends nothing more', opts, async () => {
  const ctx = makeRelay();
  const body = goodBody();
  const req1 = await signedRequest(body);
  const req2 = req1.clone();
  assert.equal((await ctx.relay.fetch(req1)).status, 202);
  const second = await ctx.relay.fetch(req2);
  assert.equal(second.status, 409);
  assert.equal((await second.json()).error, 'replay');
  assert.equal(ctx.email.sent.length, 1);
});

test('rotation: a request signed with the next secret is accepted', opts, async () => {
  const ctx = makeRelay({ env: { MAIL_RELAY_HMAC_SECRET_NEXT: NEXT_SECRET } });
  assert.equal((await call(ctx, goodBody(), { secret: NEXT_SECRET })).status, 202);
  assert.equal((await call(ctx, goodBody({ to: 'other@example.org' }), { secret: SECRET })).status, 202);
});

test('policy: off-allowlist link 422, html 422, wrong sender 422, extra field 422', opts, async () => {
  const ctx = makeRelay();
  for (const [over, reason] of [
    [{ text: 'go https://evil.example.net/x' }, 'link_not_allowed'],
    [{ text: `<b>x</b> ${LINK}` }, 'text_not_plain'],
    [{ from: 'Evil <evil@example.org>' }, 'sender_not_allowed'],
    [{ html: '<b>x</b>' }, 'unexpected_field'],
    [{ to: 'a@example.org,b@example.org' }, 'recipient_not_single'],
  ]) {
    const r = await call(ctx, goodBody(over));
    assert.equal(r.status, 422, JSON.stringify(over));
    assert.equal(r.body.error, reason);
  }
  assert.equal(ctx.email.sent.length, 0);
});

test('body that is not JSON is 400; wrong content type 415; oversize 413', opts, async () => {
  const ctx = makeRelay();
  assert.equal((await call(ctx, null, { raw: 'not json' })).body.error, 'body_not_json');
  assert.equal((await call(ctx, goodBody(), { headers: { 'content-type': 'text/plain' } })).status, 415);
  const big = await call(ctx, null, { raw: JSON.stringify({ text: 'x'.repeat(17 * 1024) }) });
  assert.equal(big.status, 413);
});

test('kill switch: env flag and D1 flag both stop sending (503); clearing the D1 flag resumes', opts, async () => {
  const off = makeRelay({ env: { MAIL_RELAY_DISABLED: '1' } });
  assert.equal((await call(off, goodBody())).status, 503);
  assert.equal(off.email.sent.length, 0);
  const ctx = makeRelay();
  await ctx.db.prepare("INSERT INTO control (key, value) VALUES ('disabled', '1')").run();
  assert.equal((await call(ctx, goodBody())).body.error, 'relay_disabled');
  assert.equal((await (await ctx.relay.fetch(new Request('https://mail.example.test/healthz'))).json()).status, 'disabled');
  await ctx.db.prepare("DELETE FROM control WHERE key = 'disabled'").run();
  assert.equal((await call(ctx, goodBody())).status, 202);
});

test('daily cap: the 11th message on a fresh warm-up day is refused (429 daily_cap)', opts, async () => {
  const ctx = makeRelay({ env: { MAIL_WARMUP_START: '2026-12-09' } }); // day 0 => cap 10
  for (let i = 0; i < 10; i += 1) {
    const r = await call(ctx, goodBody({ to: `user${i}@example.org` }));
    assert.equal(r.status, 202, `message ${i}`);
  }
  const r = await call(ctx, goodBody({ to: 'user99@example.org' }));
  assert.equal(r.status, 429);
  assert.equal(r.body.error, 'daily_cap');
  assert.equal(ctx.email.sent.length, 10);
});

test('no warm-up date fails safe at the most conservative cap; a future start sends nothing', opts, async () => {
  const none = makeRelay({ env: { MAIL_WARMUP_START: '' } });
  for (let i = 0; i < 10; i += 1) assert.equal((await call(none, goodBody({ to: `u${i}@example.org` }))).status, 202);
  assert.equal((await call(none, goodBody({ to: 'u10@example.org' }))).status, 429);
  const future = makeRelay({ env: { MAIL_WARMUP_START: '2027-01-01' } });
  assert.equal((await call(future, goodBody())).body.error, 'daily_cap');
});

test('per-recipient spacing: a second message to the same address within a minute is 429', opts, async () => {
  const ctx = makeRelay();
  const at = () => ({ t: Math.floor(ctx.clock.t / 1000) });
  assert.equal((await call(ctx, goodBody(), at())).status, 202);
  ctx.clock.t += 10_000;
  assert.equal((await call(ctx, goodBody(), at())).body.error, 'recipient_spacing');
  ctx.clock.t += 61_000;
  assert.equal((await call(ctx, goodBody(), at())).status, 202);
});

test('suppressed recipient: 202 like a real send, nothing delivered', opts, async () => {
  const ctx = makeRelay();
  await ctx.relay.store.suppress(await ctx.relay.store.recipientHash(RECIPIENT), 'hard_bounce', NOW);
  assert.equal((await call(ctx, goodBody())).status, 202);
  assert.equal(ctx.email.sent.length, 0);
  assert.equal((await ctx.relay.store.counters()).suppressed, 1);
});

test('Free plan: an unverified recipient is refused by Email Service; the relay still answers 202 and counts it', opts, async () => {
  for (const code of ['E_RECIPIENT_PLAN_RESTRICTED', 'E_RECIPIENT_NOT_ALLOWED']) {
    const ctx = makeRelay({ email: fakeEmail({ failWith: code }) });
    const r = await call(ctx, goodBody());
    assert.equal(r.status, 202);
    assert.equal((await ctx.relay.store.counters()).recipient_refused, 1);
    assert.equal(ctx.logs.some((l) => l.code === code), true);
  }
});

test('provider limits map to 429, suspension to 503, anything else to 502', opts, async () => {
  assert.equal((await call(makeRelay({ email: fakeEmail({ failWith: 'E_DAILY_LIMIT_EXCEEDED' }) }), goodBody())).body.error, 'provider_limit');
  assert.equal((await call(makeRelay({ email: fakeEmail({ failWith: 'E_ACCOUNT_SUSPENDED' }) }), goodBody())).status, 503);
  const other = makeRelay({ email: fakeEmail({ failWith: 'E_DELIVERY_FAILED' }) });
  assert.equal((await call(other, goodBody())).body.error, 'upstream_unavailable');
  assert.equal((await other.relay.store.counters()).handoff_failed, 1);
});

test('logs and stored state never contain the address, the link, the secret or the subject', opts, async () => {
  const ctx = makeRelay();
  await call(ctx, goodBody());
  await call(ctx, goodBody({ text: 'go https://evil.example.net/x' }));
  const dump = JSON.stringify(ctx.logs)
    + JSON.stringify(ctx.db.sqlite.prepare('SELECT * FROM sends').all())
    + JSON.stringify(ctx.db.sqlite.prepare('SELECT * FROM nonces').all())
    + JSON.stringify(ctx.db.sqlite.prepare('SELECT * FROM counters').all());
  for (const needle of [RECIPIENT, 'example.org', LINK, '0123456789abcdef', SECRET, 'Your sign-in link', 'evil.example.net']) {
    assert.equal(dump.includes(needle), false, `leaked: ${needle}`);
  }
});

test('healthz is minimal and public; unknown routes 404; GET /v1/send 404', opts, async () => {
  const ctx = makeRelay();
  const h = await ctx.relay.fetch(new Request('https://mail.example.test/healthz'));
  assert.deepEqual(await h.json(), { status: 'ok' });
  assert.equal((await ctx.relay.fetch(new Request('https://mail.example.test/nope'))).status, 404);
  assert.equal((await ctx.relay.fetch(new Request('https://mail.example.test/v1/send'))).status, 404);
});

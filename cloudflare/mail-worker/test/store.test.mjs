import test from 'node:test';
import assert from 'node:assert/strict';
import { MailStore } from '../src/store.mjs';
import { dailyCap, recipientDecision } from '../src/limits.mjs';
import { fakeD1, HAVE_SQLITE, HASH_KEY, NOW } from './helpers.mjs';

const opts = { skip: !HAVE_SQLITE && 'node:sqlite is not available on this Node' };
const mk = () => new MailStore({ db: fakeD1(), hashKey: HASH_KEY });

test('hash key must be long enough; the recipient hash is keyed and stable', async () => {
  assert.throws(() => new MailStore({ db: {}, hashKey: 'short' }), /at least 32/);
  const a = new MailStore({ db: {}, hashKey: HASH_KEY });
  const b = new MailStore({ db: {}, hashKey: `${HASH_KEY}x` });
  assert.equal(await a.recipientHash('x@example.org'), await a.recipientHash('x@example.org'));
  assert.notEqual(await a.recipientHash('x@example.org'), await b.recipientHash('x@example.org'));
  assert.match(await a.recipientHash('x@example.org'), /^[0-9a-f]{64}$/);
});

test('nonce is claimed exactly once, even for concurrent attempts', opts, async () => {
  const s = mk();
  const results = await Promise.all([s.claimNonce('n1', NOW), s.claimNonce('n1', NOW), s.claimNonce('n1', NOW)]);
  assert.equal(results.filter(Boolean).length, 1);
  assert.equal(await s.claimNonce('n2', NOW), true);
});

test('daily budget: atomic, stops at the cap, cap 0 sends nothing, new UTC day resets', opts, async () => {
  const s = mk();
  const r = await Promise.all([1, 2, 3, 4, 5].map(() => s.reserveDaily(NOW, 3)));
  assert.equal(r.filter(Boolean).length, 3);
  assert.equal(await s.sentToday(NOW), 3);
  assert.equal(await s.reserveDaily(NOW, 0), false);
  assert.equal(await s.sentToday(NOW), 3);
  assert.equal(await s.reserveDaily(NOW + 24 * 3600 * 1000, 3), true);
  const z = mk();
  assert.equal(await z.reserveDaily(NOW, 0), false);
  assert.equal(await z.sentToday(NOW), 0);
});

test('recipient history feeds the spacing / hourly / daily caps', opts, async () => {
  const s = mk();
  const rcpt = await s.recipientHash('a@example.org');
  assert.equal(recipientDecision(await s.recentSends(rcpt, NOW), NOW), null);
  await s.recordSend(rcpt, NOW - 30_000);
  assert.equal(recipientDecision(await s.recentSends(rcpt, NOW), NOW), 'recipient_spacing');
  for (let i = 2; i <= 5; i += 1) await s.recordSend(rcpt, NOW - i * 120_000);
  assert.equal(recipientDecision(await s.recentSends(rcpt, NOW + 61_000), NOW + 61_000), 'recipient_hourly_cap');
  assert.equal(await s.recentSends(await s.recipientHash('other@example.org'), NOW).then((a) => a.length), 0);
});

test('suppression, counters, kill switch row and prune', opts, async () => {
  const s = mk();
  const rcpt = await s.recipientHash('a@example.org');
  assert.equal(await s.isSuppressed(rcpt), false);
  await s.suppress(rcpt, 'hard_bounce', NOW);
  assert.equal(await s.isSuppressed(rcpt), true);
  await s.bump('queued'); await s.bump('queued');
  assert.deepEqual(await s.counters(), { queued: 2 });
  assert.equal(await s.isDisabled(), false);
  await s.db.prepare("INSERT INTO control (key, value) VALUES ('disabled', '1')").run();
  assert.equal(await s.isDisabled(), true);
  await s.claimNonce('old', NOW - 11 * 60_000);
  await s.claimNonce('fresh', NOW - 60_000);
  await s.recordSend(rcpt, NOW - 25 * 3600_000);
  await s.prune(NOW);
  assert.equal(await s.claimNonce('old', NOW), true, 'expired nonce was pruned');
  assert.equal(await s.claimNonce('fresh', NOW), false, 'fresh nonce is kept');
  assert.equal((await s.recentSends(rcpt, NOW)).length, 0);
});

test('warm-up schedule is the relay schedule', () => {
  const o = { warmupStart: '2026-12-01', steadyCap: 1000 };
  assert.equal(dailyCap(Date.parse('2026-12-01T10:00:00Z'), o), 10);
  assert.equal(dailyCap(Date.parse('2026-12-09T10:00:00Z'), o), 30);
  assert.equal(dailyCap(Date.parse('2026-12-16T10:00:00Z'), o), 100);
  assert.equal(dailyCap(Date.parse('2026-12-23T10:00:00Z'), o), 300);
  assert.equal(dailyCap(Date.parse('2027-02-01T10:00:00Z'), o), 1000);
  assert.equal(dailyCap(Date.parse('2026-11-30T10:00:00Z'), o), 0);
  assert.equal(dailyCap(NOW, {}), 10);
});

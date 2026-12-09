import test from 'node:test';
import assert from 'node:assert/strict';
import { dailyCap, recipientDecision } from '../src/limits.mjs';
import { RelayStore, REPLAY_TTL_MS } from '../src/store.mjs';
import { createLogger, sanitize } from '../src/logger.mjs';

const day = (d, h = 12) => Date.UTC(2026, 11, d, h);

test('warm-up schedule: 10 -> 30 -> 100 -> 300 -> steady', () => {
  const o = { warmupStart: '2026-12-01', steadyCap: 1000 };
  assert.equal(dailyCap(day(1), o), 10);
  assert.equal(dailyCap(day(7), o), 10);
  assert.equal(dailyCap(day(8), o), 30);
  assert.equal(dailyCap(day(15), o), 100);
  assert.equal(dailyCap(day(22), o), 300);
  assert.equal(dailyCap(Date.UTC(2027, 0, 5), o), 1000);
  assert.equal(dailyCap(day(22), { ...o, steadyCap: 50 }), 50);
});

test('warm-up fails safe: no start date -> 10/day; before start -> 0', () => {
  assert.equal(dailyCap(day(8)), 10);
  assert.equal(dailyCap(day(8), { warmupStart: 'garbage' }), 10);
  assert.equal(dailyCap(day(8), { warmupStart: '2026-12-20' }), 0);
});

test('recipient decision boundaries', () => {
  const now = day(8);
  assert.equal(recipientDecision([], now), null);
  assert.equal(recipientDecision([now - 59_999], now), 'recipient_spacing');
  assert.equal(recipientDecision([now - 60_000], now), null);
  const hour = [1, 2, 3, 4, 5].map((i) => now - i * 61_000);
  assert.equal(recipientDecision(hour, now), 'recipient_hourly_cap');
  const dayList = Array.from({ length: 10 }, (_, i) => now - (2 + i) * 60 * 60_000);
  assert.equal(recipientDecision(dayList, now), 'recipient_daily_cap');
});

test('store: keyed hashes differ by key, replay entries expire, prune drops old data', () => {
  const a = new RelayStore({ hashKey: 'k'.repeat(32) });
  const b = new RelayStore({ hashKey: 'j'.repeat(32) });
  assert.notEqual(a.recipientHash('x@example.org'), b.recipientHash('x@example.org'));
  assert.match(a.recipientHash('x@example.org'), /^[0-9a-f]{64}$/);
  const now = day(8);
  a.rememberNonce('n1', now);
  assert.equal(a.seenNonce('n1', now + REPLAY_TTL_MS - 1), true);
  assert.equal(a.seenNonce('n1', now + REPLAY_TTL_MS), false);
  a.recordSend('h', now);
  a.prune(now + 25 * 60 * 60_000);
  assert.deepEqual(a.state.recipients, {});
  assert.deepEqual(a.state.replay, {});
  assert.throws(() => new RelayStore({ hashKey: 'short' }));
});

test('logger drops unknown fields and unsafe values', () => {
  assert.deepEqual(sanitize({ reqId: 'abc', text: 'secret body', to: 'a@b.c', reason: 'has space', rcpt: 'a@b.c', count: 3 }), { reqId: 'abc', count: 3 });
  const lines = [];
  createLogger((l) => lines.push(l), () => 0).log('send', { subject: 'Confirm', result: 'queued' });
  assert.deepEqual(JSON.parse(lines[0]), { ts: '1970-01-01T00:00:00.000Z', result: 'queued', event: 'send' });
});

// State in D1. Every decision that must not race (replay, daily budget) is ONE atomic
// SQL statement checked through `meta.changes`, never read-then-write.
// Recipients are stored only as keyed hashes (HMAC-SHA256, MAIL_RELAY_HASH_KEY).
import { hmacHex } from './crypto.mjs';
import { DAY_MS, utcDay } from './limits.mjs';

export const REPLAY_TTL_MS = 10 * 60 * 1000;

export class MailStore {
  constructor({ db, hashKey }) {
    if (!db) throw new Error('D1 binding is required');
    if (!hashKey || String(hashKey).length < 32) throw new Error('recipient hash key must be at least 32 characters');
    this.db = db;
    this.hashKey = String(hashKey);
  }

  recipientHash(address) {
    return hmacHex(this.hashKey, [address]);
  }

  async isDisabled() {
    const row = await this.db.prepare("SELECT value FROM control WHERE key = 'disabled'").first();
    return row?.value === '1';
  }

  // true = first time this signature is seen; false = replay.
  async claimNonce(nonce, nowMs) {
    const r = await this.db.prepare('INSERT OR IGNORE INTO nonces (nonce, at) VALUES (?1, ?2)').bind(nonce, nowMs).run();
    return r.meta.changes === 1;
  }

  async isSuppressed(rcpt) {
    const row = await this.db.prepare('SELECT 1 AS x FROM suppression WHERE rcpt = ?1').bind(rcpt).first();
    return Boolean(row);
  }

  async suppress(rcpt, reason, nowMs) {
    await this.db.prepare('INSERT OR REPLACE INTO suppression (rcpt, reason, at) VALUES (?1, ?2, ?3)').bind(rcpt, reason, nowMs).run();
  }

  async recentSends(rcpt, nowMs) {
    const { results } = await this.db.prepare('SELECT at FROM sends WHERE rcpt = ?1 AND at > ?2').bind(rcpt, nowMs - DAY_MS).all();
    return results.map((r) => r.at);
  }

  async recordSend(rcpt, nowMs) {
    await this.db.prepare('INSERT INTO sends (rcpt, at) VALUES (?1, ?2)').bind(rcpt, nowMs).run();
  }

  // Atomically reserve one slot of today's budget. false = cap reached (or cap <= 0).
  async reserveDaily(nowMs, cap) {
    if (!(cap > 0)) return false;
    const r = await this.db
      .prepare('INSERT INTO daily (day, n) VALUES (?1, 1) ON CONFLICT (day) DO UPDATE SET n = n + 1 WHERE n < ?2')
      .bind(utcDay(nowMs), cap)
      .run();
    return r.meta.changes === 1;
  }

  async sentToday(nowMs) {
    const row = await this.db.prepare('SELECT n FROM daily WHERE day = ?1').bind(utcDay(nowMs)).first();
    return row?.n ?? 0;
  }

  async bump(name) {
    await this.db.prepare('INSERT INTO counters (name, n) VALUES (?1, 1) ON CONFLICT (name) DO UPDATE SET n = n + 1').bind(name).run();
  }

  async counters() {
    const { results } = await this.db.prepare('SELECT name, n FROM counters').all();
    return Object.fromEntries(results.map((r) => [r.name, r.n]));
  }

  // Drops expired replay entries, old send times and inbound metadata. Run from a cron trigger.
  prune(nowMs) {
    return pruneState(this.db, nowMs);
  }
}


export async function pruneState(db, nowMs) {
  await db.batch([
    db.prepare('DELETE FROM nonces WHERE at < ?1').bind(nowMs - REPLAY_TTL_MS),
    db.prepare('DELETE FROM sends WHERE at < ?1').bind(nowMs - DAY_MS),
    db.prepare('DELETE FROM daily WHERE day < ?1').bind(utcDay(nowMs - 8 * DAY_MS)),
    db.prepare('DELETE FROM inbound WHERE at < ?1').bind(nowMs - 30 * DAY_MS),
  ]);
}

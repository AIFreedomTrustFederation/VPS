// Small persistent state for the relay: replay cache, per-recipient send times,
// daily totals, suppression list and handed-off message tracking.
//
// Privacy: recipients are stored ONLY as keyed hashes (HMAC-SHA256 with a local
// key, so the file cannot be reversed with a dictionary of addresses). No
// subject, text, link or address is ever written here.
import { createHmac, randomBytes, randomUUID } from 'node:crypto';
import { existsSync, mkdirSync, readFileSync, renameSync, writeFileSync, openSync, closeSync, fsyncSync, unlinkSync } from 'node:fs';
import { dirname, join } from 'node:path';

export const HOUR_MS = 60 * 60 * 1000;
export const DAY_MS = 24 * HOUR_MS;
export const REPLAY_TTL_MS = 10 * 60 * 1000;
export const PENDING_KEEP_MS = 72 * HOUR_MS;

export function emptyState() {
  return { version: 1, replay: {}, recipients: {}, daily: {}, suppression: {}, pending: {}, counters: {}, nativeAdmissions: {} };
}

export class RelayStore {
  // dir: null => memory only (tests). hashKey: secret used to key recipient hashes.
  constructor({ dir = null, hashKey }) {
    if (!hashKey || String(hashKey).length < 32) throw new Error('recipient hash key must be at least 32 characters');
    this.hashKey = String(hashKey);
    this.dir = dir;
    this.file = dir ? join(dir, 'relay-state.json') : null;
    this.state = emptyState();
    if (this.file && existsSync(this.file)) {
      const parsed = JSON.parse(readFileSync(this.file, 'utf8'));
      if (parsed?.version !== 1) throw new Error('unsupported relay state version');
      this.state = { ...emptyState(), ...parsed };
    }
  }

  recipientHash(normalizedEmail) {
    return createHmac('sha256', this.hashKey).update(`rcpt:${normalizedEmail}`).digest('hex');
  }

  save() {
    if (!this.file) return;
    mkdirSync(this.dir, { recursive: true, mode: 0o700 });
    const tmp = `${this.file}.${randomBytes(12).toString('hex')}.tmp`;
    let fd;
    try {
      fd = openSync(tmp,'wx',0o600);
      writeFileSync(fd, JSON.stringify(this.state)); fsyncSync(fd);
      closeSync(fd); fd = undefined;
      renameSync(tmp, this.file);
      for (const dir of [this.dir, dirname(this.dir)]) {
        const d = openSync(dir,'r'); try { fsyncSync(d); } finally { closeSync(d); }
      }
    } finally {
      if (fd !== undefined) closeSync(fd);
      try { unlinkSync(tmp); } catch (err) { if (err.code !== 'ENOENT') throw err; }
    }
  }

  // Single relay process owns this state file. A charged reservation is
  // persisted before queue creation; signed retries resume its original ID.
  admissionKey(requestId) {
    return createHmac('sha256',this.hashKey).update('native-admission-id:v1:').update(requestId).digest('hex');
  }
  admissionDigest(raw, route) {
    return createHmac('sha256',this.hashKey).update('native-admission-body:v1:').update(JSON.stringify([route.url,route.from ?? null,route.receiptNodeId ?? null])).update('\0').update(raw).digest('hex');
  }
  nativeAdmission(key) { return this.state.nativeAdmissions[key] || null; }
  reserveNativeAdmission({key,digest,expiresAt,rcpt,nonce,nowMs}) {
    if (this.nativeAdmission(key)) throw new Error('admission already exists');
    if (Object.keys(this.state.nativeAdmissions).length >= 10000) throw new Error('admission capacity');
    const record = {id:randomUUID(),digest,expiresAt,admitted:false};
    this.state.nativeAdmissions[key] = record;
    this.rememberNonce(nonce,nowMs);
    this.recordSend(rcpt,nowMs);
    this.save();
    return record;
  }
  markNativeAdmitted(key) {
    const record = this.nativeAdmission(key);
    if (!record) throw new Error('admission missing');
    record.admitted = true; this.save();
  }

  bump(name, by = 1) {
    this.state.counters[name] = (this.state.counters[name] || 0) + by;
  }

  // ---- replay cache -------------------------------------------------------
  seenNonce(nonce, nowMs) {
    const exp = this.state.replay[nonce];
    return typeof exp === 'number' && exp > nowMs;
  }
  rememberNonce(nonce, nowMs, ttlMs = REPLAY_TTL_MS) {
    this.state.replay[nonce] = nowMs + ttlMs;
  }

  // ---- per-recipient history ---------------------------------------------
  recentSends(hash, nowMs) {
    return (this.state.recipients[hash] || []).filter((t) => t > nowMs - DAY_MS);
  }
  recordSend(hash, nowMs) {
    const list = this.recentSends(hash, nowMs);
    list.push(nowMs);
    this.state.recipients[hash] = list;
    const day = utcDay(nowMs);
    this.state.daily[day] = (this.state.daily[day] || 0) + 1;
  }
  sentToday(nowMs) {
    return this.state.daily[utcDay(nowMs)] || 0;
  }

  // ---- suppression -------------------------------------------------------
  isSuppressed(hash) {
    return Boolean(this.state.suppression[hash]);
  }
  suppress(hash, reason, nowMs) {
    if (!this.state.suppression[hash]) this.state.suppression[hash] = { reason, at: nowMs };
  }
  unsuppress(hash) {
    const had = Boolean(this.state.suppression[hash]);
    delete this.state.suppression[hash];
    return had;
  }

  // ---- handed-off messages (QueueMsgID -> recipient hash) ----------------
  trackPending(queueMsgId, hash, nowMs) {
    this.state.pending[String(queueMsgId)] = { r: hash, at: nowMs, s: 'queued' };
  }
  pending(queueMsgId) {
    return this.state.pending[String(queueMsgId)] || null;
  }

  // Drop expired replay entries, old recipient history, old day totals and
  // stale pending records. Returns nothing; caller saves.
  prune(nowMs) {
    for (const [k, a] of Object.entries(this.state.nativeAdmissions)) if (a.expiresAt <= nowMs - DAY_MS) delete this.state.nativeAdmissions[k];
    for (const [k, exp] of Object.entries(this.state.replay)) if (exp <= nowMs) delete this.state.replay[k];
    for (const [k, list] of Object.entries(this.state.recipients)) {
      const kept = list.filter((t) => t > nowMs - DAY_MS);
      if (kept.length) this.state.recipients[k] = kept; else delete this.state.recipients[k];
    }
    const keepDays = new Set([utcDay(nowMs), utcDay(nowMs - DAY_MS)]);
    for (const day of Object.keys(this.state.daily)) if (!keepDays.has(day)) delete this.state.daily[day];
    for (const [k, p] of Object.entries(this.state.pending)) if (p.at <= nowMs - PENDING_KEEP_MS) delete this.state.pending[k];
  }
}

export function utcDay(ms) {
  return new Date(ms).toISOString().slice(0, 10);
}

// Native outbox persistence primitive. Local-filesystem coordination uses
// SQLite's OS-backed writer locks; no timestamp-based lock stealing.
// Key material is supplied by the caller; never persist it beside queue records.
import { randomBytes, randomUUID, createCipheriv, createDecipheriv, createHash } from 'node:crypto';
import { mkdirSync, lstatSync, openSync, closeSync, fsyncSync, writeFileSync, readFileSync, readdirSync, renameSync, linkSync, unlinkSync, constants } from 'node:fs';
import { DatabaseSync } from 'node:sqlite';
import { performance } from 'node:perf_hooks';
import { join, dirname } from 'node:path';

const ID = /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/;
const aad = id => Buffer.from('aift.native-outbox.v1:' + id);
function syncDir(path) { const fd = openSync(path, 'r'); try { fsyncSync(fd); } finally { closeSync(fd); } }
function requireId(id) { if (!ID.test(id)) throw new Error('invalid outbox id'); }
function envelopeId(envelope) { return createHash('sha256').update(JSON.stringify(envelope)).digest('hex'); }
const EMPTY = { attempted: 0, delivered: 0, expired: 0, blocked: 0 };
const MAX_DRAIN_MS = 10 * 60 * 1000;

// No lock-file unlink, stale timestamp, PID reuse, or takeover race. SQLite
// releases the OS lock when the connection closes or the process dies.
// Separate databases let admission proceed while a transport is in flight.
// These are coordination files only; message bytes stay in encrypted records.
function acquireLock(dir, name, waitMs = 0) {
  const path = join(dir, name);
  // Never open/close an existing SQLite inode outside SQLite: POSIX may
  // release this process's active advisory locks on an unrelated close.
  try {
    const fd = openSync(path, constants.O_CREAT | constants.O_EXCL | constants.O_WRONLY | constants.O_NOFOLLOW, 0o600);
    closeSync(fd);
  } catch (err) { if (err.code !== 'EEXIST') throw err; }
  const st = lstatSync(path);
  if (!st.isFile() || (st.mode & 0o077)) throw new Error('outbox coordination file must be private');
  const db = new DatabaseSync(path);
  try {
    db.exec('PRAGMA busy_timeout = ' + waitMs);
    // Materialize a real database and acquire a write transaction on an
    // actual page. An empty SQLite inode is not a portable lock primitive.
    db.exec('CREATE TABLE IF NOT EXISTS coordination (id INTEGER PRIMARY KEY CHECK(id=1), epoch INTEGER NOT NULL)');
    db.exec('BEGIN IMMEDIATE');
    db.exec('INSERT INTO coordination(id,epoch) VALUES (1,1) ON CONFLICT(id) DO UPDATE SET epoch=epoch+1');
  } catch (err) {
    db.close();
    const primary = Number(err.errcode) & 0xff;
    if (primary === 5 || primary === 6) return null;
    throw err;
  }
  return () => { try { db.exec('ROLLBACK'); } finally { db.close(); } };
}


export class NativeOutbox {
  #key;
  #draining = false;
  constructor({ dir, key, maxRecords = 1000, retentionMs = 7 * 24 * 60 * 60 * 1000, now = Date.now }) {
    if (typeof dir !== 'string' || !dir || !Buffer.isBuffer(key) || key.length !== 32) throw new Error('outbox requires private directory and 32-byte key');
    if (!Number.isSafeInteger(maxRecords) || maxRecords < 1) throw new Error('invalid outbox capacity');
    if (!Number.isFinite(retentionMs) || retentionMs < 0) throw new Error('invalid outbox retention');
    this.dir = dir; this.maxRecords = maxRecords; this.retentionMs = retentionMs; this.now = now; this.#key = Buffer.from(key);
    try { mkdirSync(dir, { mode: 0o700 }); syncDir(dirname(dir)); }
    catch (err) { if (err.code !== 'EEXIST') throw err; }
    const st = lstatSync(dir);
    if (!st.isDirectory() || (st.mode & 0o077)) throw new Error('outbox directory must be private');
    // Mixed old/new writers are unsupported. Stop the old relay and inspect
    // any legacy lock before removing it during the offline upgrade.
    try { lstatSync(join(dir, '.lock')); throw new Error('legacy outbox lock requires offline migration'); }
    catch (err) { if (err.code !== 'ENOENT') throw err; }
  }
  #path(id) { requireId(id); return join(this.dir, id + '.json'); }
  ids() { return readdirSync(this.dir).filter(name => name.endsWith('.json') && ID.test(name.slice(0, -5))).map(name => name.slice(0, -5)).sort(); }
  get(id) {
    const path = this.#path(id);
    let raw;
    try { raw = readFileSync(path); } catch (err) { if (err.code === 'ENOENT') return null; throw err; }
    if (raw.length > 65536) throw new Error('outbox record exceeds bound');
    const box = JSON.parse(raw);
    if (box.v !== 1) throw new Error('invalid outbox version');
    const iv = Buffer.from(box.iv, 'base64'), tag = Buffer.from(box.tag, 'base64');
    if (iv.length !== 12 || tag.length !== 16) throw new Error('invalid outbox envelope');
    const decipher = createDecipheriv('aes-256-gcm', this.#key, iv);
    decipher.setAAD(aad(id)); decipher.setAuthTag(tag);
    const rec = JSON.parse(Buffer.concat([decipher.update(Buffer.from(box.data, 'base64')), decipher.final()]));
    if (rec.id !== id || rec.wireId !== envelopeId(rec.envelope) || !['queued', 'delivered', 'expired'].includes(rec.state)) throw new Error('outbox integrity');
    return rec;
  }
  #write(rec, create) {
    const path = this.#path(rec.id), temp = path + '.' + randomBytes(12).toString('hex') + '.tmp';
    const iv = randomBytes(12), cipher = createCipheriv('aes-256-gcm', this.#key, iv);
    cipher.setAAD(aad(rec.id));
    const bytes = Buffer.concat([cipher.update(JSON.stringify(rec), 'utf8'), cipher.final()]);
    const encoded = JSON.stringify({ v: 1, iv: iv.toString('base64'), tag: cipher.getAuthTag().toString('base64'), data: bytes.toString('base64') });
    if (Buffer.byteLength(encoded) > 65536) throw new Error('outbox record exceeds bound');
    let fd;
    try {
      fd = openSync(temp, 'wx', 0o600);
      writeFileSync(fd, encoded); fsyncSync(fd); closeSync(fd); fd = undefined;
      if (create) { linkSync(temp, path); unlinkSync(temp); } else renameSync(temp, path);
      syncDir(this.dir);
    } finally {
      if (fd !== undefined) closeSync(fd);
      try { unlinkSync(temp); } catch (err) { if (err.code !== 'ENOENT') throw err; }
    }
  }
  enqueue({ from, to, subject, text, expiresAt, id = randomUUID() }) {
    requireId(id);
    if (![from, to, subject, text].every((x) => typeof x === 'string')) throw new Error('invalid outbox message');
    // The logical id travels in the envelope so the wire digest binds the
    // message identifier and content, not just the content.
    const envelope = id ? { id, from, to, subject, text } : { from, to, subject, text };
    if (Buffer.byteLength(JSON.stringify(envelope)) > 16384) throw new Error('outbox message exceeds bound');
    const now = this.now();
    if (!Number.isSafeInteger(expiresAt) || expiresAt <= now) throw new Error('invalid message expiry');
    const wireId = envelopeId(envelope);
    return this.#withMutation(() => {
      const previous = this.get(id);
      if (previous) {
        if (previous.wireId !== wireId || previous.expiresAt !== expiresAt) throw new Error('outbox id conflict');
        return previous;
      }
      if (this.ids().length >= this.maxRecords) throw new Error('outbox capacity exhausted');
      const rec = { id, wireId, envelope, createdAt: now, expiresAt, state: 'queued', attempts: 0, nextAttemptAt: now };
      this.#write(rec, true);
      return rec;
    });
  }
  #withMutation(fn) {
    const release = acquireLock(this.dir, '.admission.sqlite', 1000);
    if (!release) throw new Error('outbox admission busy');
    try { return fn(); } finally { release(); }
  }
  async #withLock(fn) {
    const release = acquireLock(this.dir, '.drain.sqlite');
    if (!release) return { ...EMPTY, locked: true };
    const deadline = performance.now() + MAX_DRAIN_MS;
    try { return await fn(() => performance.now() < deadline); }
    finally { release(); }
  }
  // The injected delivery function must validate the authenticated remote receipt.
  // A receipt counts only when it binds this logical id AND the content digest;
  // a local queue id or generic response is not proof of delivery.
  async drainOnce({ deliver, enabled = () => true, maxJobs = 10, onlyId = null }) {
    if (this.#draining || !enabled()) return { ...EMPTY, locked: false };
    if (typeof deliver !== 'function' || !Number.isSafeInteger(maxJobs) || maxJobs < 1) throw new Error('invalid drain options');
    this.#draining = true;
    try {
      return await this.#withLock(async (withinLease) => {
        const result = { ...EMPTY };
        const ids = onlyId ? [onlyId] : this.ids();
        for (const id of ids) {
          if (!enabled() || !withinLease()) break;
          if (result.attempted + result.expired >= maxJobs) break;
          let rec;
          try { rec = this.get(id); } catch { result.blocked += 1; continue; } // fail closed per record; keep draining valid ones
          if (!rec || rec.state !== 'queued') continue;
          const now = this.now();
          if (rec.expiresAt <= now) {
            this.#write({ ...rec, state: 'expired', finishedAt: now }, false); result.expired += 1; continue;
          }
          if (rec.nextAttemptAt > now) continue;
          if (!enabled() || !withinLease()) break;
          const attempt = { ...rec, attempts: rec.attempts + 1, nextAttemptAt: now + Math.min(300000, 1000 * 2 ** Math.min(rec.attempts, 8)) };
          // Persist the attempt before awaiting transport; a crash leaves a retry.
          this.#write(attempt, false);
          // Already in-flight delivery may finish; do not start another after disablement.
          if (!enabled() || !withinLease()) break;
          result.attempted += 1;
          let receipt;
          try { receipt = await deliver(structuredClone(rec.envelope), { id, wireId: rec.wireId, expiresAt: rec.expiresAt }); }
          catch { continue; }
          if (!withinLease()) break;
          if (receipt?.ok !== true || receipt?.id !== rec.id || receipt?.wireId !== rec.wireId) continue;
          this.#write({ ...attempt, state: 'delivered', finishedAt: this.now(), receipt: { id: receipt.id, wireId: receipt.wireId, node: receipt.node ?? null, auth: receipt.auth ?? null, ...(receipt.receiptVersion === 1 ? {receiptVersion:1,nodeId:receipt.nodeId,recipient:receipt.recipient,signature:receipt.signature} : {}) } }, false);
          result.delivered += 1;
        }
        return result;
      });
    } finally { this.#draining = false; }
  }
  // Terminal-record retention. Per-record deletion is idempotent, so an
  // interrupted cleanup simply leaves records for the next run.
  cleanup({ retentionMs = this.retentionMs } = {}) {
    if (!Number.isFinite(retentionMs) || retentionMs < 0) throw new Error('invalid outbox retention');
    return this.#withMutation(() => {
      const cutoff = this.now() - retentionMs;
      let removed = 0;
      for (const id of this.ids()) {
        let rec;
        try { rec = this.get(id); } catch { continue; }
        if (rec.state === 'queued') continue;
        const finished = rec.finishedAt ?? rec.createdAt;
        // Keep the record for the entire signed admission window.
        if (finished <= cutoff && rec.expiresAt <= this.now()) {
          try { unlinkSync(this.#path(id)); removed += 1; } catch (err) { if (err.code !== 'ENOENT') throw err; }
        }
      }
      syncDir(this.dir);
      return removed;
    });
  }
}

// Durable recipient mailbox for native delivery. Bodies live here (a mailbox
// must display them); the relay state file stays metadata-only. Files are keyed
// by SHA-256 of the exact delivered body, so a retry or replay of the same
// bytes collides instead of duplicating the message.
import { createHash, randomBytes, createCipheriv, createDecipheriv } from 'node:crypto';
import { closeSync, existsSync, fsyncSync, linkSync, mkdirSync, openSync, readFileSync, readdirSync, rmSync, unlinkSync, writeFileSync } from 'node:fs';
import { dirname, join } from 'node:path';

function syncPath(path) {
  const fd = openSync(path, 'r');
  try { fsyncSync(fd); } finally { closeSync(fd); }
}

const DEFAULT_RETENTION_MS = 30 * 24 * 60 * 60 * 1000;
const ID_RE = /^[0-9a-f]{64}$|^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

function putFile(file, data) {
  const tmp = `${file}.${randomBytes(12).toString('hex')}.tmp`;
  let fd, duplicate = false;
  try {
    fd = openSync(tmp, 'wx', 0o600); writeFileSync(fd, data); fsyncSync(fd);
    closeSync(fd); fd = undefined;
    try { linkSync(tmp, file); } catch (err) {
      if (err.code !== 'EEXIST') throw err;
      duplicate = true; syncPath(file);
    }
    unlinkSync(tmp); syncPath(dirname(file)); return duplicate;
  } finally {
    if (fd !== undefined) closeSync(fd);
    try { unlinkSync(tmp); } catch (err) { if (err.code !== 'ENOENT') throw err; }
  }
}

export class MailboxStore {
  #key = null;
  // dir: null => memory only (tests). retentionMs: prune older messages.
  constructor({ dir = null, retentionMs = DEFAULT_RETENTION_MS, now = () => Date.now(), key = null } = {}) {
    this.dir = dir ? String(dir) : null;
    this.retentionMs = retentionMs;
    this.now = now;
    if (this.dir) {
      mkdirSync(this.dir, { recursive: true, mode: 0o700 });
      syncPath(dirname(this.dir));
      const marker = join(this.dir, '.encrypted-v1');
      if (key !== null) {
        if (!Buffer.isBuffer(key) || key.length !== 32) throw new Error('invalid mailbox encryption key');
        this.#key = Buffer.from(key);
        const fingerprint = createHash('sha256').update('aift.mailbox.key.v1:').update(key).digest('hex');
        if (!existsSync(marker)) {
          if (readdirSync(this.dir).some(name => name.endsWith('.json'))) throw new Error('mailbox migration required; refusing mixed storage');
          putFile(marker, fingerprint);
        }
        if (readFileSync(marker, 'utf8') !== fingerprint) throw new Error('mailbox key mismatch');
      } else if (existsSync(marker)) throw new Error('encrypted mailbox requires key; downgrade refused');
    }
  }

  get enabled() {
    return Boolean(this.dir);
  }

  keyFor(rawBody) {
    return createHash('sha256').update(rawBody).digest('hex');
  }

  // Atomic 0600 write; returns duplicate:true when the exact body is present.
  put(id, message) {
    if (!this.enabled) throw new Error('mailbox not configured');
    if (!ID_RE.test(id)) throw new Error('invalid mailbox id');
    const file = join(this.dir, `${id}.json`);
    // Check on every admission so an older plaintext-mode instance cannot
    // write after encrypted mode is commissioned.
    if (!this.#key && existsSync(join(this.dir, '.encrypted-v1'))) throw new Error('encrypted mailbox requires key');
    return { duplicate: putFile(file, this.#encode(id, message)), id };
  }

  #encode(id, message) {
    const raw = JSON.stringify(message);
    if (!this.#key) return raw;
    const iv = randomBytes(12), cipher = createCipheriv('aes-256-gcm', this.#key, iv);
    cipher.setAAD(Buffer.from('aift.mailbox.v1:' + id));
    const data = Buffer.concat([cipher.update(raw, 'utf8'), cipher.final()]);
    return JSON.stringify({v:1, iv:iv.toString('base64'), tag:cipher.getAuthTag().toString('base64'), data:data.toString('base64')});
  }

  #decode(id, raw) {
    const box = JSON.parse(raw);
    if (!this.#key) {
      if (box.v === 1 && box.data) throw new Error('encrypted mailbox requires key');
      return box;
    }
    if (box.v !== 1) throw new Error('plaintext or unknown mailbox record');
    const iv = Buffer.from(box.iv, 'base64'), tag = Buffer.from(box.tag, 'base64');
    if (iv.length !== 12 || tag.length !== 16) throw new Error('invalid encrypted mailbox record');
    const decipher = createDecipheriv('aes-256-gcm', this.#key, iv);
    decipher.setAAD(Buffer.from('aift.mailbox.v1:' + id)); decipher.setAuthTag(tag);
    const record = JSON.parse(Buffer.concat([decipher.update(Buffer.from(box.data, 'base64')), decipher.final()]));
    if (record.id !== id) throw new Error('mailbox identity mismatch');
    return record;
  }

  list(limit = 50) {
    if (!this.enabled) return [];
    const out = [];
    for (const entry of readdirSync(this.dir)) {
      if (!entry.endsWith('.json')) continue;
      try {
        const msg = this.#decode(entry.slice(0, -5), readFileSync(join(this.dir, entry), 'utf8'));
        if (msg && msg.id) out.push(msg);
      } catch {
        // Skip unreadable or corrupt entries; never fail the whole listing.
      }
    }
    out.sort((a, b) => b.receivedAt - a.receivedAt);
    return out.slice(0, Math.max(1, Math.min(100, Number(limit) || 50)));
  }

  get(id) {
    if (!this.enabled || !ID_RE.test(id)) return null;
    const file = join(this.dir, `${id}.json`);
    if (!existsSync(file)) return null;
    try {
      return this.#decode(id, readFileSync(file, 'utf8'));
    } catch {
      return null;
    }
  }

  prune(nowMs = this.now()) {
    if (!this.enabled) return 0;
    const cutoff = nowMs - this.retentionMs;
    let removed = 0;
    for (const entry of readdirSync(this.dir)) {
      if (!entry.endsWith('.json')) continue;
      try {
        const msg = this.#decode(entry.slice(0, -5), readFileSync(join(this.dir, entry), 'utf8'));
        if (msg && typeof msg.receivedAt === 'number' && msg.receivedAt <= cutoff) {
          rmSync(join(this.dir, entry));
          removed += 1;
        }
      } catch {
        // Skip unreadable entries.
      }
    }
    if (removed) syncPath(this.dir);
    return removed;
  }
}

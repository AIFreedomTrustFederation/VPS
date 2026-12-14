// Durable recipient mailbox for native delivery. Bodies live here (a mailbox
// must display them); the relay state file stays metadata-only. Files are keyed
// by SHA-256 of the exact delivered body, so a retry or replay of the same
// bytes collides instead of duplicating the message.
import { createHash, randomBytes } from 'node:crypto';
import { closeSync, existsSync, fsyncSync, linkSync, mkdirSync, openSync, readFileSync, readdirSync, rmSync, unlinkSync, writeFileSync } from 'node:fs';
import { dirname, join } from 'node:path';

function syncPath(path) {
  const fd = openSync(path, 'r');
  try { fsyncSync(fd); } finally { closeSync(fd); }
}

const DEFAULT_RETENTION_MS = 30 * 24 * 60 * 60 * 1000;
const ID_RE = /^[0-9a-f]{64}$|^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

export class MailboxStore {
  // dir: null => memory only (tests). retentionMs: prune older messages.
  constructor({ dir = null, retentionMs = DEFAULT_RETENTION_MS, now = () => Date.now() } = {}) {
    this.dir = dir ? String(dir) : null;
    this.retentionMs = retentionMs;
    this.now = now;
    if (this.dir) {
      mkdirSync(this.dir, { recursive: true, mode: 0o700 });
      syncPath(dirname(this.dir));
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
    // Commit without clobbering a competing writer; sync before acknowledgment.
    const tmp = `${file}.${randomBytes(12).toString('hex')}.tmp`;
    let fd;
    let duplicate = false;
    try {
      fd = openSync(tmp, 'wx', 0o600);
      writeFileSync(fd, JSON.stringify(message));
      fsyncSync(fd);
      closeSync(fd); fd = undefined;
      try { linkSync(tmp, file); }
      catch (err) {
        if (err.code !== 'EEXIST') throw err;
        duplicate = true;
        syncPath(file);
      }
      unlinkSync(tmp);
      syncPath(this.dir);
      return { duplicate, id };
    } finally {
      if (fd !== undefined) closeSync(fd);
      try { unlinkSync(tmp); } catch (err) { if (err.code !== 'ENOENT') throw err; }
    }
  }

  list(limit = 50) {
    if (!this.enabled) return [];
    const out = [];
    for (const entry of readdirSync(this.dir)) {
      if (!entry.endsWith('.json')) continue;
      try {
        const msg = JSON.parse(readFileSync(join(this.dir, entry), 'utf8'));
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
      return JSON.parse(readFileSync(file, 'utf8'));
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
        const msg = JSON.parse(readFileSync(join(this.dir, entry), 'utf8'));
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

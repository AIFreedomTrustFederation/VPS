// Native outbox persistence primitive. Single authorized writer per directory.
// Integration with the relay, quota reservation and node credentials is separate.
// Key material is supplied by the caller; never persist it beside queue records.
import { randomBytes, randomUUID, createCipheriv, createDecipheriv, createHash } from 'node:crypto';
import { mkdirSync, lstatSync, openSync, closeSync, fsyncSync, writeFileSync, readFileSync, readdirSync, renameSync, linkSync, unlinkSync } from 'node:fs';
import { join, dirname } from 'node:path';

const ID = /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/;
const aad = id => Buffer.from('aift.native-outbox.v1:' + id);
function syncDir(path) { const fd = openSync(path, 'r'); try { fsyncSync(fd); } finally { closeSync(fd); } }
function requireId(id) { if (!ID.test(id)) throw new Error('invalid outbox id'); }
function envelopeId(envelope) { return createHash('sha256').update(JSON.stringify(envelope)).digest('hex'); }

export class NativeOutbox {
  #key;
  #draining = false;
  constructor({ dir, key, maxRecords = 1000, now = Date.now }) {
    if (typeof dir !== 'string' || !dir || !Buffer.isBuffer(key) || key.length !== 32) throw new Error('outbox requires private directory and 32-byte key');
    if (!Number.isSafeInteger(maxRecords) || maxRecords < 1) throw new Error('invalid outbox capacity');
    this.dir = dir; this.maxRecords = maxRecords; this.now = now; this.#key = Buffer.from(key);
    try { mkdirSync(dir, { mode: 0o700 }); syncDir(dirname(dir)); }
    catch (err) { if (err.code !== 'EEXIST') throw err; }
    const st = lstatSync(dir);
    if (!st.isDirectory() || (st.mode & 0o077)) throw new Error('outbox directory must be private');
  }
  #path(id) { requireId(id); return join(this.dir, id + '.json'); }
  ids() { return readdirSync(this.dir).filter(name => name.endsWith('.json') && ID.test(name.slice(0,-5))).map(name => name.slice(0,-5)).sort(); }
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
    if (rec.id !== id || rec.wireId !== envelopeId(rec.envelope) || !['queued','delivered','expired'].includes(rec.state)) throw new Error('outbox integrity');
    return rec;
  }
  #write(rec, create) {
    const path = this.#path(rec.id), temp = path + '.' + randomBytes(12).toString('hex') + '.tmp';
    const iv = randomBytes(12), cipher = createCipheriv('aes-256-gcm', this.#key, iv);
    cipher.setAAD(aad(rec.id));
    const bytes = Buffer.concat([cipher.update(JSON.stringify(rec), 'utf8'), cipher.final()]);
    const encoded = JSON.stringify({ v:1, iv:iv.toString('base64'), tag:cipher.getAuthTag().toString('base64'), data:bytes.toString('base64') });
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
    if (![from,to,subject,text].every(x => typeof x === 'string')) throw new Error('invalid outbox message');
    const envelope = { from, to, subject, text };
    if (Buffer.byteLength(JSON.stringify(envelope)) > 16384) throw new Error('outbox message exceeds bound');
    const now = this.now();
    if (!Number.isSafeInteger(expiresAt) || expiresAt <= now) throw new Error('invalid message expiry');
    const wireId = envelopeId(envelope);
    const previous = this.get(id);
    if (previous) {
      if (previous.wireId !== wireId || previous.expiresAt !== expiresAt) throw new Error('outbox id conflict');
      return previous;
    }
    if (this.ids().length >= this.maxRecords) throw new Error('outbox capacity exhausted');
    const rec = { id, wireId, envelope, createdAt:now, expiresAt, state:'queued', attempts:0, nextAttemptAt:now };
    this.#write(rec, true);
    return rec;
  }
  // The injected delivery function must validate the authenticated remote receipt.
  // It must send the original envelope bytes, not rebuild from a mutable route.
  // A local queue id is not yet a protocol message id; V1 wire identity is a hash.
  async drainOnce({ deliver, enabled = () => true, maxJobs = 10 }) {
    if (this.#draining || !enabled()) return { attempted:0, delivered:0, expired:0 };
    if (typeof deliver !== 'function' || !Number.isSafeInteger(maxJobs) || maxJobs < 1) throw new Error('invalid drain options');
    this.#draining = true;
    const result = { attempted:0, delivered:0, expired:0 };
    try {
      for (const id of this.ids()) {
        if (!enabled() || result.attempted + result.expired >= maxJobs) break;
        const rec = this.get(id);
        if (!rec || rec.state !== 'queued') continue;
        const now = this.now();
        if (rec.expiresAt <= now) {
          this.#write({ ...rec, state:'expired', finishedAt:now }, false); result.expired++; continue;
        }
        if (rec.nextAttemptAt > now) continue;
        result.attempted++;
        const attempt = { ...rec, attempts: rec.attempts + 1, nextAttemptAt: now + Math.min(300000, 1000 * 2 ** Math.min(rec.attempts, 8)) };
        // Persist the attempt before awaiting transport; a crash leaves a retry.
        this.#write(attempt, false);
        let receipt;
        try { receipt = await deliver(structuredClone(rec.envelope), { id, wireId:rec.wireId, expiresAt:rec.expiresAt }); }
        catch { continue; }
        if (receipt?.ok !== true || receipt?.id !== rec.wireId) continue;
        this.#write({ ...attempt, state:'delivered', finishedAt:this.now() }, false);
        result.delivered++;
      }
      return result;
    } finally { this.#draining = false; }
  }
}

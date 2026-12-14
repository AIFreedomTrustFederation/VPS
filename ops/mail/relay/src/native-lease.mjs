// Receiver-authoritative execution leases. One durable authority per receiver;
// not a consensus protocol. Never copy or replace a live authority database.
import { sign, verify, randomUUID } from 'node:crypto';
import { DatabaseSync } from 'node:sqlite';
import { openSync, closeSync, lstatSync, constants } from 'node:fs';

export const MAX_LEASE_MS = 600_000;
export const MAIL_LEASE_MS = 30_000;
const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/;
const DIGEST = /^[0-9a-f]{64}$/;
const NODE = /^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$/;
const SIG = /^[A-Za-z0-9_-]{86}$/;
const safeTime = n => Number.isSafeInteger(n) && n >= 0;
const validKey = key => key?.asymmetricKeyType === 'ed25519';
const matches = (pattern, value) => typeof value === 'string' && pattern.test(value);
const requestFields = r => [r.sender, r.receiver, r.id, r.wireId, r.attempt, r.requestedAt];
const grantFields = g => [...requestFields(g), g.generation, g.issuedAt, g.expiresAt];
const bytes = (domain, fields) => Buffer.from(JSON.stringify([domain, ...fields]));
const signature = (key, domain, fields) => sign(null, bytes(domain, fields), key).toString('base64url');
function authentic(key, domain, fields, sig) {
  if (!validKey(key) || typeof sig !== 'string' || !SIG.test(sig)) return false;
  try { return verify(null, bytes(domain, fields), key, Buffer.from(sig, 'base64url')); } catch { return false; }
}
function validRequest(r) {
  return r && r.version === 1 && matches(NODE, r.sender) && matches(NODE, r.receiver) &&
    matches(UUID, r.id) && matches(DIGEST, r.wireId) && matches(UUID, r.attempt) && safeTime(r.requestedAt);
}
function validGrant(g) {
  return validRequest(g) && Number.isSafeInteger(g.generation) && g.generation > 0 &&
    safeTime(g.issuedAt) && safeTime(g.expiresAt) && g.expiresAt > g.issuedAt && g.expiresAt - g.issuedAt <= MAX_LEASE_MS;
}
export function makeLeaseRequest({ sender, receiver, id, wireId, privateKey, now = Date.now(), attempt = randomUUID() }) {
  const r = { version: 1, sender, receiver, id, wireId, attempt, requestedAt: now };
  if (!validRequest(r) || !validKey(privateKey)) throw new Error('invalid lease request');
  return { ...r, signature: signature(privateKey, 'aift.native.lease-request.v1', requestFields(r)) };
}
export function verifyLeaseGrant(g, { request, publicKey, now = Date.now() }) {
  return !!(validGrant(g) && validRequest(request) && requestFields(g).every((v, i) => v === requestFields(request)[i]) &&
    safeTime(now) && g.issuedAt <= now + 5000 && now < g.expiresAt &&
    authentic(publicKey, 'aift.native.lease-grant.v1', grantFields(g), g.signature));
}
export function makeLeaseProof(grant, privateKey) {
  if (!validGrant(grant) || !validKey(privateKey)) throw new Error('invalid lease proof');
  return signature(privateKey, 'aift.native.lease-use.v1', [...grantFields(grant), grant.signature]);
}
export class LeaseError extends Error {
  constructor(reason, status = 409) { super(reason); this.reason = reason; this.status = status; }
}
export class LeaseAuthority {
  #db; #node; #key; #peers; #now; #max;
  constructor({ path, nodeId, privateKey, peers, now = Date.now, maxRecords = 100_000 }) {
    if (!matches(NODE, nodeId) || !validKey(privateKey) || !(peers instanceof Map) || !Number.isSafeInteger(maxRecords) || maxRecords < 1) throw new Error('invalid lease authority');
    for (const [id, key] of peers) if (!matches(NODE, id) || !validKey(key)) throw new Error('invalid lease peer');
    try { closeSync(openSync(path, constants.O_CREAT | constants.O_EXCL | constants.O_WRONLY | constants.O_NOFOLLOW, 0o600)); }
    catch (err) { if (err.code !== 'EEXIST') throw err; }
    const st = lstatSync(path);
    if (!st.isFile() || (st.mode & 0o077)) throw new Error('lease database must be private');
    this.#db = new DatabaseSync(path);
    this.#node = nodeId; this.#key = privateKey; this.#peers = new Map(peers); this.#now = now; this.#max = maxRecords;
    try {
      this.#db.exec('PRAGMA busy_timeout=1000; PRAGMA synchronous=FULL; CREATE TABLE IF NOT EXISTS lease_meta (singleton INTEGER PRIMARY KEY CHECK(singleton=1), node TEXT NOT NULL, clock INTEGER NOT NULL); CREATE TABLE IF NOT EXISTS leases (id TEXT PRIMARY KEY, sender TEXT NOT NULL, wire TEXT NOT NULL, grant TEXT NOT NULL);');
      this.#db.prepare('INSERT OR IGNORE INTO lease_meta VALUES (1, ?, 0)').run(nodeId);
      if (this.#db.prepare('SELECT node FROM lease_meta WHERE singleton=1').get().node !== nodeId) throw new Error('lease authority node mismatch');
    } catch (err) { this.#db.close(); throw err; }
  }
  close() { this.#db.close(); }
  #transaction(fn) {
    this.#db.exec('BEGIN IMMEDIATE');
    let transactionOpen = true;
    try {
      const now = this.#now();
      const previous = this.#db.prepare('SELECT clock FROM lease_meta WHERE singleton=1').get().clock;
      if (!safeTime(now) || now < previous) throw new LeaseError('lease_clock_rollback', 503);
      this.#db.prepare('UPDATE lease_meta SET clock=? WHERE singleton=1').run(now);
      // Even a rejected request can observe a later clock. Preserve that
      // watermark while rolling back failed authority mutations.
      this.#db.exec('SAVEPOINT operation');
      let value, failure, failed = false;
      try { value = fn(now); } catch (err) { failed = true; failure = err; this.#db.exec('ROLLBACK TO operation'); }
      this.#db.exec('RELEASE operation');
      this.#db.exec('COMMIT');
      transactionOpen = false;
      if (failed) throw failure;
      return value;
    } catch (err) { if (transactionOpen) this.#db.exec('ROLLBACK'); throw err; }
  }
  issue(r) {
    if (!validRequest(r) || r.receiver !== this.#node || !authentic(this.#peers.get(r.sender), 'aift.native.lease-request.v1', requestFields(r), r.signature)) throw new LeaseError('lease_request_auth', 401);
    return this.#transaction(now => {
      if (r.requestedAt > now + 5000 || r.requestedAt < now - 15_000) throw new LeaseError('lease_request_stale', 401);
      const row = this.#db.prepare('SELECT * FROM leases WHERE id=?').get(r.id);
      let generation = 1;
      if (row) {
        if (row.sender !== r.sender || row.wire !== r.wireId) throw new LeaseError('lease_identity_conflict');
        const old = JSON.parse(row.grant);
        if (now < old.expiresAt) {
          if (requestFields(old).every((v, i) => v === requestFields(r)[i])) return old;
          throw new LeaseError('lease_busy');
        }
        if (old.attempt === r.attempt) throw new LeaseError('lease_attempt_expired');
        generation = old.generation + 1;
      } else if (this.#db.prepare('SELECT COUNT(*) AS n FROM leases').get().n >= this.#max) throw new LeaseError('lease_capacity', 503);
      const g = { version: 1, sender: r.sender, receiver: r.receiver, id: r.id, wireId: r.wireId, attempt: r.attempt, requestedAt: r.requestedAt, generation, issuedAt: now, expiresAt: now + MAIL_LEASE_MS };
      if (!validGrant(g)) throw new LeaseError('lease_generation_invalid', 503);
      g.signature = signature(this.#key, 'aift.native.lease-grant.v1', grantFields(g));
      this.#db.prepare('INSERT INTO leases VALUES (?, ?, ?, ?) ON CONFLICT(id) DO UPDATE SET grant=excluded.grant').run(g.id, g.sender, g.wireId, JSON.stringify(g));
      return g;
    });
  }
  // The synchronous effect runs under the SAME durable authority writer lock as
  // issuance. No successor can be granted while the storage boundary executes.
  // Effects must be idempotent and durable before return; no async callbacks.
  use(g, proof, { id, wireId }, effect) {
    if (!validGrant(g) || g.receiver !== this.#node || g.id !== id || g.wireId !== wireId ||
        !authentic(this.#peers.get(g.sender), 'aift.native.lease-use.v1', [...grantFields(g), g.signature], proof)) throw new LeaseError('lease_use_auth', 401);
    if (typeof effect !== 'function' || effect.constructor.name === 'AsyncFunction') throw new Error('lease effect must be synchronous');
    return this.#transaction(now => {
      const row = this.#db.prepare('SELECT grant FROM leases WHERE id=?').get(id);
      if (!row) throw new LeaseError('lease_unknown');
      const active = JSON.parse(row.grant);
      if (active.signature !== g.signature || !grantFields(active).every((v, i) => v === grantFields(g)[i])) throw new LeaseError('lease_fenced');
      if (now < active.issuedAt || now >= active.expiresAt) throw new LeaseError('lease_expired');
      const result = effect();
      if (result && typeof result.then === 'function') throw new Error('lease effect returned a promise');
      return result;
    });
  }
}

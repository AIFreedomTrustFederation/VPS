// Private-preview sessions only. No identity issuance or workload authorization.
import { createHmac, randomBytes } from 'node:crypto';
import { closeSync, constants, lstatSync, mkdirSync, openSync } from 'node:fs';
import { dirname, isAbsolute } from 'node:path';
import { DatabaseSync } from 'node:sqlite';

export const CLOUD_SESSION_COOKIE = '__Host-aift_cloud_session';
export const CLOUD_SESSION_MAX_AGE_SECONDS = 12 * 60 * 60;
const LIMIT = 256;
const VALID = /^[a-f0-9]{64}$/;

function digest(cookie: string, credential: string): string {
  return createHmac('sha256', credential).update('aift-cloud-preview/v1:').update(cookie).digest('hex');
}

function openStore(path: string): DatabaseSync {
  if (!path || !isAbsolute(path)) throw new Error('Cloud session store unavailable');
  const dir = dirname(path);
  try { mkdirSync(dir, { mode: 0o700 }); } catch (e) {
    if ((e as NodeJS.ErrnoException).code !== 'EEXIST') throw e;
  }
  const info = lstatSync(dir);
  if (!info.isDirectory() || (info.mode & 0o077) !== 0) throw new Error('Cloud session directory must be private');
  try {
    const fd = openSync(path, constants.O_WRONLY | constants.O_CREAT | constants.O_EXCL | constants.O_NOFOLLOW, 0o600);
    closeSync(fd);
  } catch (e) {
    if ((e as NodeJS.ErrnoException).code !== 'EEXIST') throw e;
  }
  const file = lstatSync(path);
  if (!file.isFile() || file.nlink !== 1 || (file.mode & 0o077) !== 0) throw new Error('Cloud session file must be private');
  const db = new DatabaseSync(path);
  try {
    db.exec('PRAGMA busy_timeout=5000; PRAGMA synchronous=FULL; CREATE TABLE IF NOT EXISTS preview_sessions_v1 (digest TEXT PRIMARY KEY, expires INTEGER NOT NULL) STRICT;');
    return db;
  } catch (error) { db.close(); throw error; }
}

export function issueCloudSession(path: string, credential: string, previous = '', now = Math.floor(Date.now()/1000)): string {
  if (!credential) throw new Error('Cloud credential unavailable');
  const cookie = randomBytes(32).toString('hex');
  const db = openStore(path);
  try {
    db.exec('BEGIN IMMEDIATE');
    try {
      db.prepare('DELETE FROM preview_sessions_v1 WHERE expires <= ?').run(now);
      if (VALID.test(previous)) db.prepare('DELETE FROM preview_sessions_v1 WHERE digest = ?').run(digest(previous, credential));
      const count = db.prepare('SELECT count(*) AS n FROM preview_sessions_v1').get();
      if (!count || Number(count.n) >= LIMIT) throw new Error('Cloud session limit reached');
      db.prepare('INSERT INTO preview_sessions_v1 (digest, expires) VALUES (?, ?)').run(digest(cookie, credential), now + CLOUD_SESSION_MAX_AGE_SECONDS);
      db.exec('COMMIT');
      return cookie;
    } catch (error) { db.exec('ROLLBACK'); throw error; }
  } finally { db.close(); }
}

export function validCloudSession(path: string, credential: string, cookie: string, now = Math.floor(Date.now()/1000)): boolean {
  if (!credential || !VALID.test(cookie)) return false;
  try {
    const db = openStore(path);
    try {
      const row = db.prepare('SELECT expires FROM preview_sessions_v1 WHERE digest = ?').get(digest(cookie, credential));
      return Boolean(row && Number(row.expires) > now && Number(row.expires) <= now + CLOUD_SESSION_MAX_AGE_SECONDS);
    } finally { db.close(); }
  } catch { return false; }
}

// A successful logout commits deletion before the browser cookie is cleared.
export function revokeCloudSession(path: string, credential: string, cookie: string): void {
  if (!credential) throw new Error('Cloud credential unavailable');
  if (!VALID.test(cookie)) return;
  const db = openStore(path);
  try { db.prepare('DELETE FROM preview_sessions_v1 WHERE digest = ?').run(digest(cookie, credential)); }
  finally { db.close(); }
}

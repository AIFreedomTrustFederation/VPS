import { createRequire } from 'node:module';
import { readFileSync } from 'node:fs';
import { hmacHex } from '../src/crypto.mjs';
import { loadConfig } from '../src/config.mjs';
import { createRelay } from '../src/relay.mjs';

export const FROM = 'AI Freedom Trust Federation <no-reply@mail.aifreedomtrust.com>';
export const BASE = 'https://booksmith.aifreedomtrust.com';
export const SECRET = 'test-hmac-secret-0123456789abcdef-current';
export const NEXT_SECRET = 'test-hmac-secret-0123456789abcdef-next0000';
export const HASH_KEY = 'test-hash-key-0123456789abcdef0123456789';
export const NOW = Date.parse('2026-12-09T12:00:00Z');
export const RECIPIENT = 'founder@example.org';
export const LINK = `${BASE}/auth/verify?t=0123456789abcdef`;

// node:sqlite is the real SQLite engine D1 is built on, so the atomic statements are
// exercised for real. Skipped (not failed) on a Node without node:sqlite.
let DatabaseSync = null;
try { ({ DatabaseSync } = createRequire(import.meta.url)('node:sqlite')); } catch { DatabaseSync = null; }
export const HAVE_SQLITE = DatabaseSync !== null;

class Stmt {
  constructor(sqlite, sql, args = []) { this.sqlite = sqlite; this.sql = sql; this.args = args; }
  bind(...args) { return new Stmt(this.sqlite, this.sql, args); }
  run() {
    const r = this.sqlite.prepare(this.sql).run(...this.args);
    return Promise.resolve({ success: true, meta: { changes: Number(r.changes) } });
  }
  first() { return Promise.resolve(this.sqlite.prepare(this.sql).get(...this.args) ?? null); }
  all() { return Promise.resolve({ results: this.sqlite.prepare(this.sql).all(...this.args) }); }
}

export function fakeD1() {
  const sqlite = new DatabaseSync(':memory:');
  sqlite.exec(readFileSync(new URL('../migrations/0001_init.sql', import.meta.url), 'utf8'));
  return {
    sqlite,
    prepare: (sql) => new Stmt(sqlite, sql),
    async batch(stmts) { return Promise.all(stmts.map((s) => s.run())); },
  };
}

export function fakeEmail({ failWith = null } = {}) {
  const sent = [];
  return {
    sent,
    async send(message) {
      if (failWith) { const e = new Error(`fake ${failWith}`); e.code = failWith; throw e; }
      sent.push(message);
      return { messageId: `m${sent.length}` };
    },
  };
}

export function baseEnv(over = {}) {
  return {
    MAIL_FROM: FROM,
    MAIL_PUBLIC_BASE_URL: BASE,
    MAIL_RELAY_HMAC_SECRET: SECRET,
    MAIL_RELAY_HASH_KEY: HASH_KEY,
    MAIL_WARMUP_START: '2026-10-01', // past the 35-day warm-up: steady cap
    MAIL_DAILY_CAP_MAX: '1000',
    ...over,
  };
}

export function makeRelay({ env = {}, email = fakeEmail(), db = fakeD1(), clock = { t: NOW } } = {}) {
  const logs = [];
  const relay = createRelay({ config: loadConfig(baseEnv(env)), db, email, log: (e, f) => logs.push({ e, ...f }), now: () => clock.t });
  return { relay, db, email, logs, clock };
}

export function goodBody(over = {}) {
  return { from: FROM, to: RECIPIENT, subject: 'Your sign-in link', text: `Open this link within 30 minutes:\n${LINK}\n`, ...over };
}

// Signs exactly like the producer (FetchEmailSender): t=<s>,v1=HMAC(secret, `${t}.${body}`).
export async function signedRequest(body, { secret = SECRET, t = Math.floor(NOW / 1000), raw = null, headers = {}, method = 'POST', path = '/v1/send' } = {}) {
  const text = raw ?? JSON.stringify(body);
  const v1 = await hmacHex(secret, [`${t}.`, new TextEncoder().encode(text)]);
  return new Request(`https://mail.example.test${path}`, {
    method,
    headers: { 'content-type': 'application/json', 'x-aift-signature': `t=${t},v1=${v1}`, ...headers },
    body: method === 'GET' ? undefined : text,
  });
}

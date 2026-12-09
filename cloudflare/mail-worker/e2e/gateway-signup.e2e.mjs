// Local end-to-end: the REAL gateway sign-up code (www.aifreedomtrust.com,
// .github/federation-mcp-candidate on fiam/fiam41-email-verification) talking over
// HTTP to the REAL aift-mail relay code from this directory. Cloudflare's
// destination-address API and Email Sending are mocked; nothing leaves the box.
//
//   GATEWAY_DIR=/path/to/www.aifreedomtrust.com/.github/federation-mcp-candidate \
//     node cloudflare/mail-worker/e2e/gateway-signup.e2e.mjs
//
// Exit 0 only if every step passes. Prints step names only (no address, token or link).
import http from 'node:http';
import { randomBytes } from 'node:crypto';
import { pathToFileURL } from 'node:url';
import { join } from 'node:path';
import { createRelay } from '../src/relay.mjs';
import { loadConfig } from '../src/config.mjs';
import { fakeD1, fakeEmail, HAVE_SQLITE } from '../test/helpers.mjs';

const GW = process.env.GATEWAY_DIR;
if (!GW) { console.error('set GATEWAY_DIR'); process.exit(2); }
if (!HAVE_SQLITE) { console.error('node:sqlite is required'); process.exit(2); }
const imp = (p) => import(pathToFileURL(join(GW, p)).href);
const { AccountsLogic } = await imp('src/accounts.mjs');
const { buildGatedEmailSender } = await imp('src/email-destinations.mjs');
const { DatabaseSync } = await import('node:sqlite');

const SECRET = randomBytes(32).toString('hex');
const HASH_KEY = randomBytes(32).toString('hex');
const ACCOUNT = '0123456789abcdef0123456789abcdef';
const CF_TOKEN = 'mock-email-routing-addresses-token-0000';
const FROM = 'AI Freedom Trust Federation <no-reply@mail.aifreedomtrust.com>';
const BASE = 'https://booksmith.aifreedomtrust.com';
const results = [];
const check = (name, ok) => { results.push(ok); console.log(`[${ok ? 'PASS' : 'FAIL'}] ${name}`); };

// aift-mail relay on a local port (same code that runs on Cloudflare).
const db = fakeD1();
const email = fakeEmail();
const relay = createRelay({
  config: loadConfig({ MAIL_FROM: FROM, MAIL_PUBLIC_BASE_URL: BASE, MAIL_RELAY_HMAC_SECRET: SECRET, MAIL_RELAY_HASH_KEY: HASH_KEY, MAIL_DAILY_CAP_MAX: '100' }),
  db, email, log: () => {}, now: () => Date.now(),
});
const relayHits = [];
const server = http.createServer(async (req, res) => {
  const chunks = []; for await (const c of req) chunks.push(c);
  const r = await relay.fetch(new Request(`http://127.0.0.1${req.url}`, { method: req.method, headers: req.headers, body: req.method === 'GET' ? undefined : Buffer.concat(chunks) }));
  relayHits.push(r.status);
  res.writeHead(r.status, { 'content-type': 'application/json' }); res.end(await r.text());
});
await new Promise((ok) => server.listen(0, '127.0.0.1', ok));
const relayUrl = `http://127.0.0.1:${server.address().port}/v1/send`;

// Mock Cloudflare destination-address API.
const dest = [];
const cfFetch = async (url, init) => {
  const u = new URL(url); const reply = (s, b) => new Response(JSON.stringify(b), { status: s });
  if (init.headers.authorization !== `Bearer ${CF_TOKEN}`) return reply(403, { success: false });
  if (init.method === 'GET') return reply(200, { success: true, result: dest.slice(), result_info: { total_pages: 1 } });
  if (init.method === 'POST') { const row = { id: randomBytes(16).toString('hex'), email: JSON.parse(init.body).email, created: new Date().toISOString(), verified: null }; dest.push(row); return reply(200, { success: true, result: row }); }
  if (init.method === 'DELETE') { const id = u.pathname.split('/').pop(); const i = dest.findIndex((d) => d.id === id); if (i >= 0) dest.splice(i, 1); return reply(200, { success: true }); }
  return reply(404, { success: false });
};

// Gateway: the sender exactly as index.js builds it, from env.
const env = {
  EMAIL_WEBHOOK_URL: relayUrl, EMAIL_WEBHOOK_ALLOW_HTTP: '1', EMAIL_WEBHOOK_SECRET: SECRET, EMAIL_FROM: FROM,
  EMAIL_DESTINATION_GATE: 'cloudflare', CF_EMAIL_ACCOUNT_ID: ACCOUNT, CF_EMAIL_DESTINATIONS_TOKEN: CF_TOKEN,
};
const sender = buildGatedEmailSender(env, { fetchImpl: async (url, init) => (String(url).startsWith('https://api.cloudflare.com/') ? cfFetch(url, init) : fetch(url, init)), log: () => {} });
const sdb = new DatabaseSync(':memory:');
const storage = {
  sql: { exec(q, ...a) { const s = sdb.prepare(q); if (/^SELECT/i.test(q)) return { toArray: () => s.all(...a) }; s.run(...a); return { toArray: () => [] }; } },
  transactionSync(fn) { sdb.exec('BEGIN'); try { const r = fn(); sdb.exec('COMMIT'); return r; } catch (e) { sdb.exec('ROLLBACK'); throw e; } },
};
let now = Date.now();
const store = new AccountsLogic(storage, { clock: () => now, iterations: 100000, emailSender: sender, emailBaseUrl: BASE });
const quiet = console.error; console.error = () => {};
try {
  const USER = 'founder-e2e'; const PW = `pw-${randomBytes(12).toString('hex')}`; const ADDR = `member-${randomBytes(4).toString('hex')}@example.org`; const IP = '2001:db8:7:7::1';
  const r1 = await store.register({ username: USER, password: PW, email: ADDR }, IP);
  check('sign-up answers the generic pending_verification body', r1.status === 'pending_verification');
  check('sign-up registers the address with Cloudflare (provider confirmation) and sends nothing yet', dest.length === 1 && relayHits.length === 0 && email.sent.length === 0);
  now += 61_000;
  await store.resendVerification({ email: ADDR }, IP);
  check('resend before the Cloudflare confirmation still sends nothing', relayHits.length === 0);
  dest[0].verified = new Date().toISOString();
  db.sqlite.exec("INSERT INTO control(key, value) VALUES('disabled', '1')");
  now += 61_000;
  await store.resendVerification({ email: ADDR }, IP);
  check('kill switch on: relay answers 503 and nothing is delivered', relayHits.at(-1) === 503 && email.sent.length === 0);
  db.sqlite.exec("DELETE FROM control WHERE key = 'disabled'");
  now += 61_000;
  await store.resendVerification({ email: ADDR }, IP);
  check('verified destination: signed request accepted by the relay (202)', relayHits.at(-1) === 202);
  const m = email.sent.at(-1);
  check('relay hands exactly one plain-text message to Email Sending, from the fixed sender', email.sent.length === 1 && m && !m.html && /mail\.aifreedomtrust\.com/.test(JSON.stringify(m.from)));
  const link = (m?.text || '').match(/https:\/\/booksmith\.aifreedomtrust\.com\/login#verify-email=([A-Za-z0-9%_-]+)/);
  check('message carries the gateway one-time link under the allow-listed base', Boolean(link));
  const v = await store.verifyEmail({ token: decodeURIComponent(link[1]) });
  check('opening the link is accepted (single-use token)', Boolean(v));
  const s = await store.login({ username: USER, password: PW });
  check('the member can sign in after verifying', Boolean(s?.token));
  await store.delete(s.token, { password: PW });
  check('account deletion removes the Cloudflare destination address', dest.length === 0);
  const d1Text = JSON.stringify(db.sqlite.prepare('SELECT * FROM sends').all()) + JSON.stringify(db.sqlite.prepare('SELECT * FROM nonces').all());
  check('relay state holds no plaintext address', !d1Text.includes(ADDR) && !/example[.]org/.test(d1Text));
} catch (err) {
  check(`unexpected error: ${String(err?.code || err?.message || err).slice(0, 80)}`, false);
} finally {
  console.error = quiet;
  server.close();
}
const ok = results.length > 0 && results.every(Boolean);
console.log(ok ? `GATEWAY -> RELAY LOCAL E2E: PASS (${results.length}/${results.length})` : 'GATEWAY -> RELAY LOCAL E2E: FAIL');
process.exit(ok ? 0 : 1);

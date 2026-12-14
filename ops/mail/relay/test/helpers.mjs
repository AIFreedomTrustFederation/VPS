import { createServer } from 'node:http';
import { randomBytes } from 'node:crypto';
import { mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { signWebhook } from './fixtures/gateway/email.mjs';
import { RelayStore } from '../src/store.mjs';
import { MailboxStore } from '../src/mailbox.mjs';
import { MoxClient } from '../src/mox-client.mjs';
import { createLogger } from '../src/logger.mjs';
import { createRelay } from '../src/app.mjs';
import { normalizeBaseUrl, parseFrom } from '../src/policy.mjs';

export const FROM = 'AI Freedom Trust Federation <no-reply@mail.aifreedomtrust.com>';
export const BASE = 'https://booksmith.aifreedomtrust.com';
export const SECRET = 'test-hmac-secret-0123456789abcdef-current';
export const NEXT_SECRET = 'test-hmac-secret-0123456789abcdef-next0000';

export function testConfig(overrides = {}) {
  return {
    sender: { raw: FROM, ...parseFrom(FROM) },
    base: normalizeBaseUrl(BASE),
    hmacSecrets: [SECRET],
    bearerToken: null,
    webhookToken: 'test-webhook-token-0123456789abcdef0123',
    warmupStart: null,
    steadyDailyCap: 1000,
    disabled: false,
    killSwitchFile: null,
    mailboxToken: null,
    nativeRoutes: [],
    ...overrides,
  };
}

export const B_SECRET = 'test-hmac-secret-0123456789abcdef-bbbbb';
export const MB_TOKEN = 'mailbox-token-0123456789abcdef0123456789';
export const B_DOMAIN = 'node-b.aift.test';

export function postSigned(url, body, { t = Math.floor(Date.now() / 1000), secret = SECRET, path = '/v1/send' } = {}) {
  const raw = JSON.stringify(body);
  const sig = signWebhook(secret, t, raw);
  return fetch(`${url}${path}`, {
    method: 'POST',
    headers: { 'content-type': 'application/json', 'x-aift-signature': sig },
    body: raw,
  }).then(async (res) => ({ status: res.status, json: await res.json(), sig, raw }));
}

export async function startPair({ clock, bConfig = {}, killSwitchFile = null } = {}) {
  const dirA = mkdtempSync(join(tmpdir(), 'relay-a-'));
  const dirB = mkdtempSync(join(tmpdir(), 'relay-b-'));
  const mox = await startFakeMox();
  const bKill = killSwitchFile ? join(dirB, killSwitchFile) : null;
  const b = await startRelay({
    moxUrl: mox.url,
    stateDir: dirB,
    clock,
    config: testConfig({ hmacSecrets: [B_SECRET], mailboxToken: MB_TOKEN, ...(bKill ? { killSwitchFile: bKill } : {}), ...bConfig }),
  });
  const a = await startRelay({
    moxUrl: mox.url,
    stateDir: dirA,
    clock,
    config: testConfig({
      nativeRoutes: [{ domain: B_DOMAIN, url: b.url, secret: B_SECRET, from: FROM }],
    }),
  });
  const pair = {
    dirA, dirB, mox, a, b, killFile: bKill,
    async close() {
      await close(this.a.server, this.b.server, this.mox.server);
      rmSync(this.dirA, { recursive: true, force: true });
      rmSync(this.dirB, { recursive: true, force: true });
      rmSync(`${this.dirA}-mailbox`, { recursive: true, force: true });
      rmSync(`${this.dirB}-mailbox`, { recursive: true, force: true });
    },
  };
  return pair;
}

export function listen(handler, port = 0) {
  return new Promise((resolve) => {
    const server = createServer(handler);
    server.listen(port, '127.0.0.1', () => resolve({ server, url: `http://127.0.0.1:${server.address().port}` }));
  });
}

// Minimal stand-in for Mox's webapi Send: records what it received.
export async function startFakeMox({ status = 200 } = {}) {
  const calls = [];
  let nextId = 1000;
  const state = { status };
  const { server, url } = await listen((req, res) => {
    const chunks = [];
    req.on('data', (c) => chunks.push(c));
    req.on('end', () => {
      const raw = Buffer.concat(chunks).toString('utf8');
      calls.push({ url: req.url, headers: req.headers, raw, request: JSON.parse(new URLSearchParams(raw).get('request') || 'null') });
      if (state.status !== 200) {
        res.writeHead(state.status, { 'content-type': 'application/json' });
        return res.end(JSON.stringify({ Code: 'user', Message: 'recipient someone@example.org rejected' }));
      }
      nextId += 1;
      res.writeHead(200, { 'content-type': 'application/json' });
      res.end(JSON.stringify({ MessageID: '<x@mail.aifreedomtrust.com>', Submissions: [{ Address: 'ignored', QueueMsgID: nextId, FromID: 'f' }] }));
    });
  });
  return { server, url, calls, state };
}

export async function startRelay({ config = testConfig(), clock, moxUrl, stateDir = null, port = 0 } = {}) {
  const lines = [];
  const logger = createLogger((line) => lines.push(line), clock?.now);
  const store = new RelayStore({ dir: stateDir, hashKey: 'test-hash-key-0123456789abcdef0123456789' });
  const mailbox = new MailboxStore({ dir: stateDir ? `${stateDir}-mailbox` : null });
  const mox = new MoxClient({ baseUrl: `${moxUrl}/webapi/v0/`, login: 'no-reply@mail.aifreedomtrust.com', password: 'test-password-not-real', timeoutMs: 2000 });
  const relay = createRelay({ config, store, mox, logger, mailbox, now: clock ? clock.now : Date.now });
  const { server, url } = await listen(relay.handler, port);
  return { server, url, relay, store, mailbox, lines };
}

export function fakeClock(startMs = Date.UTC(2026, 11, 8, 20, 0, 0)) {
  const c = { t: startMs };
  c.now = () => c.t;
  c.advance = (ms) => { c.t += ms; };
  return c;
}

export function token() {
  return randomBytes(24).toString('base64url');
}

export function gatewayText(link) {
  return [
    'Confirm your AI Freedom Trust email',
    '',
    'Open this link to verify your email address and finish creating your account:',
    link,
    '',
    'The link expires in 30 minutes and can be used once.',
    'If you did not create an account, you can ignore this message.',
    '',
    'AI Freedom Trust Federation',
  ].join('\n');
}

export function close(...servers) {
  return Promise.all(servers.map((s) => new Promise((r) => {
    s.closeAllConnections?.();
    s.close(() => r());
  })));
}

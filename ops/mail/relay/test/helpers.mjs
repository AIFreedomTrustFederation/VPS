import { createServer } from 'node:http';
import { randomBytes } from 'node:crypto';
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

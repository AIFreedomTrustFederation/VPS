function stripTrailingSlashes(value) {
  let end = value.length;
  while (end > 0 && value[end - 1] === '/') end--;
  return value.slice(0, end);
}
// Pluggable email delivery for the Federation gateway (FIAM-03).
//
// The gateway never owns an inbox. It builds a plain-text message and hands it
// to an EmailSender. The default production seam is an HTTPS webhook owned by a
// real email provider (see PRODUCTION-COMMISSIONING.md); a TestEmailSender is
// used by unit/integration tests and is never enabled by a production deploy.
//
// Security rules:
// * Only the SHA-256 of a token is stored by AccountsLogic. The raw token lives
//   here only inside the message this sender is asked to deliver, and is never
//   logged, persisted by this module, or returned to the client.
// * Messages are plain text. No HTML, no tracking pixels, no external fetches.
// * A sender failure must not create or reset an account; callers decide whether
//   to fail closed (registration) or let the user resend (recovery/change).
import { createHmac } from 'node:crypto';
import { PolicyError, randomToken } from './policy.mjs';

export const EMAIL_VERIFICATION_TTL_MS = 30 * 60 * 1000;          // 30 minutes
export const EMAIL_RESET_TTL_MS = 30 * 60 * 1000;                  // 30 minutes
export const EMAIL_CHANGE_TTL_MS = 30 * 60 * 1000;                 // 30 minutes
export const EMAIL_RESEND_MIN_INTERVAL_MS = 60 * 1000;             // one minute
export const EMAIL_SENDS_PER_EMAIL_PER_HOUR = 5;
export const EMAIL_SENDS_PER_EMAIL_PER_DAY = 10;
export const EMAIL_SENDS_PER_IP_PER_HOUR = 20;

const LOCAL_RE = /^[a-z0-9!#$%&'*+/=?^_`{|}~.-]+$/; // Dot placement is checked separately; no ambiguous repetition.
const LABEL_RE = /^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$/;

// Pragmatic, ASCII-only address validation. The local part is case-preserved
// for delivery but the whole address is lowercased for duplicate detection and
// storage; that is the normalization this deployment can defend.
export function normalizeEmail(value) {
  if (typeof value !== 'string') throw new PolicyError(400, 'invalid_email', 'a valid email address is required');
  const email = value.trim().toLowerCase();
  if (email.length === 0 || email.length > 254) throw new PolicyError(400, 'invalid_email', 'a valid email address is required');
  const at = email.lastIndexOf('@');
  if (at <= 0 || at !== email.indexOf('@') || at === email.length - 1) throw new PolicyError(400, 'invalid_email', 'a valid email address is required');
  const local = email.slice(0, at);
  const domain = email.slice(at + 1);
  if (local.length > 64 || local.length < 1 || local.startsWith('.') || local.endsWith('.') || local.includes('..')) {
    throw new PolicyError(400, 'invalid_email', 'a valid email address is required');
  }
  if (!LOCAL_RE.test(local)) throw new PolicyError(400, 'invalid_email', 'a valid email address is required');
  const labels = domain.split('.');
  if (labels.length < 2) throw new PolicyError(400, 'invalid_email', 'a valid email address is required');
  for (const label of labels) {
    if (!LABEL_RE.test(label)) throw new PolicyError(400, 'invalid_email', 'a valid email address is required');
  }
  if (!/^[a-z]{2,63}$/.test(labels[labels.length - 1])) {
    throw new PolicyError(400, 'invalid_email', 'a valid email address is required');
  }
  return email;
}

export function isValidEmail(value) {
  try { normalizeEmail(value); return true; } catch { return false; }
}

export function maskEmail(email) {
  const normalized = normalizeEmail(email);
  const at = normalized.lastIndexOf('@');
  const local = normalized.slice(0, at);
  const domain = normalized.slice(at + 1);
  const kept = local.length > 1 ? `${local[0]}***` : '***';
  return `${kept}@${domain}`;
}

export class EmailSender {
  get configured() { return false; }
  // message: { to, subject, text, url }
  async send() {
    throw new PolicyError(503, 'email_sender_unavailable', 'email delivery is not configured');
  }
}

export class NullEmailSender extends EmailSender {
  get configured() { return false; }
  async send() {
    throw new PolicyError(503, 'email_sender_unavailable', 'email delivery is not configured');
  }
}

// In-memory double for unit/integration tests. Messages (including the one-time
// link) exist only for the lifetime of the process and are never written to the
// gateway, a log, or a browser. Tests must not put them in evidence.
export class TestEmailSender extends EmailSender {
  constructor() { super(); this.messages = []; }
  get configured() { return true; }
  async send(message) {
    const id = randomToken(8);
    this.messages.push({ ...message, id, sentAt: new Date().toISOString() });
    return { sent: true, id };
  }
  forEmail(email) {
    const normalized = normalizeEmail(email);
    return this.messages.filter((m) => m.to === normalized);
  }
  latest(email) {
    const rows = this.forEmail(email);
    return rows.length ? rows[rows.length - 1] : null;
  }
  clear() { this.messages = []; }
  get size() { return this.messages.length; }
}

// Generic HTTPS webhook seam. The provider owns the mailbox and the submission
// secret. The gateway sends the final link in the message body over TLS; it does
// not log the body, the URL, or the response. Retries are left to the provider
// (or the operator) so a slow provider cannot hold a registration request.
export class FetchEmailSender extends EmailSender {
  constructor({ url, token = null, secret = null, from = 'AI Freedom Trust Federation <no-reply@mail.aifreedomtrust.com>', timeoutMs = 10000, fetchImpl = globalThis.fetch, allowHttp = false } = {}) {
    super();
    if (typeof url !== 'string' || (!url.startsWith('https://') && !url.startsWith('http://'))) {
      throw new PolicyError(500, 'email_sender_misconfigured', 'email webhook URL is invalid');
    }
    if (!allowHttp && !url.startsWith('https://')) {
      throw new PolicyError(500, 'email_sender_misconfigured', 'email webhook URL must use HTTPS');
    }
    if (!token && !secret) {
      throw new PolicyError(500, 'email_sender_misconfigured', 'email webhook requires a bearer token or signing secret');
    }
    this.url = url;
    this.token = token;
    this.secret = secret;
    this.from = from;
    this.timeoutMs = Number(timeoutMs) || 10000;
    this.fetchImpl = fetchImpl;
    this.allowHttp = allowHttp;
  }
  get configured() { return true; }
  async send(message) {
    const body = JSON.stringify({ from: this.from, to: message.to, subject: message.subject, text: message.text });
    const timestamp = Math.floor(Date.now() / 1000);
    const headers = { 'content-type': 'application/json', accept: 'application/json' };
    if (this.secret) headers['x-aift-signature'] = signWebhook(this.secret, timestamp, body);
    if (this.token) headers.authorization = `Bearer ${this.token}`;
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), this.timeoutMs);
    try {
      // Bind the implementation: the Workers runtime's global fetch throws
      // "Illegal invocation" when called as a detached `this.fetchImpl`.
      const doFetch = this.fetchImpl ? this.fetchImpl.bind(globalThis) : globalThis.fetch;
      const res = await doFetch(this.url, { method: 'POST', headers, body, signal: controller.signal });
      if (!res.ok) throw new Error(`email webhook responded ${res.status}`);
      return { sent: true };
    } finally {
      clearTimeout(timer);
    }
  }
}

// A sender that is visibly misconfigured (webhook URL without a usable
// credential or plain HTTP without the local override) reports itself as not
// configured so /health stays available and never claims delivery, but refuses
// to send instead of silently accepting a registration and never delivering.
class MisconfiguredEmailSender extends EmailSender {
  get configured() { return false; }
  async send() {
    throw new PolicyError(503, 'email_sender_misconfigured', 'email delivery is not configured correctly');
  }
}

export function signWebhook(secret, timestamp, body) {
  const payload = `${timestamp}.${body}`;
  return `t=${timestamp},v1=${createHmac('sha256', String(secret)).update(payload).digest('hex')}`;
}

export function buildEmailSender(env = {}) {
  if (env.EMAIL_SENDER === 'test' && env.EMAIL_TEST_DOUBLES === '1') return new TestEmailSender();
  if (env.EMAIL_WEBHOOK_URL) {
    const secret = env.EMAIL_WEBHOOK_SECRET || null;
    const token = env.EMAIL_WEBHOOK_TOKEN || null;
    if (!secret && !token) return new MisconfiguredEmailSender();
    try {
      return new FetchEmailSender({
        url: env.EMAIL_WEBHOOK_URL,
        token,
        secret,
        from: env.EMAIL_FROM || 'AI Freedom Trust Federation <no-reply@mail.aifreedomtrust.com>',
        timeoutMs: env.EMAIL_TIMEOUT_MS,
        allowHttp: env.EMAIL_WEBHOOK_ALLOW_HTTP === '1',
      });
    } catch {
      return new MisconfiguredEmailSender();
    }
  }
  return new NullEmailSender();
}

// The link uses the URL fragment, not the query string: fragments are not sent
// to the server, so a one-time token never lands in proxy, worker, or access
// logs. The SPA removes the fragment from the address bar as its first action.
export function verificationLink(baseUrl, token) {
  return `${stripTrailingSlashes(String(baseUrl))}/login#verify-email=${encodeURIComponent(token)}`;
}
export function resetLink(baseUrl, token) {
  return `${stripTrailingSlashes(String(baseUrl))}/login#reset-password=${encodeURIComponent(token)}`;
}
export function emailChangeLink(baseUrl, token) {
  return `${stripTrailingSlashes(String(baseUrl))}/login#confirm-email=${encodeURIComponent(token)}`;
}
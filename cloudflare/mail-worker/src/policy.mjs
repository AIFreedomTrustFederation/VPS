// PORT of ops/mail/relay/src/policy.mjs (Node relay). Pure JavaScript, no Node APIs, so
// it runs unchanged in a Cloudflare Worker. Keep the two files identical apart from this
// header: test/policy-parity.test.mjs fails if their behaviour diverges.
// Message-shape policy. The relay only forwards the gateway's own one-time-link
// messages: one recipient, one fixed sender, plain text, and every URL must
// point at the configured public base URL. A leaked signing secret therefore
// cannot be used to send arbitrary content or phishing links.

export const MAX_SUBJECT_CHARS = 160;
export const MAX_TEXT_CHARS = 4000;

export class PolicyViolation extends Error {
  constructor(reason) {
    super(reason);
    this.name = 'PolicyViolation';
    this.reason = reason;
  }
}

// Same rules as the gateway's normalizeEmail (email.mjs), kept in sync on purpose.
const LOCAL_RE = /^[a-z0-9!#$%&'*+/=?^_`{|}~.-]+$/; // Dot placement checked separately; no ambiguous repetition.
const LABEL_RE = /^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$/;

export function normalizeRecipient(value) {
  if (typeof value !== 'string') throw new PolicyViolation('recipient_invalid');
  const email = value.trim().toLowerCase();
  if (email.length === 0 || email.length > 254) throw new PolicyViolation('recipient_invalid');
  const at = email.lastIndexOf('@');
  if (at <= 0 || at !== email.indexOf('@') || at === email.length - 1) throw new PolicyViolation('recipient_invalid');
  const local = email.slice(0, at);
  const domain = email.slice(at + 1);
  if (local.length > 64 || local.startsWith('.') || local.endsWith('.') || local.includes('..')) throw new PolicyViolation('recipient_invalid');
  if (!LOCAL_RE.test(local)) throw new PolicyViolation('recipient_invalid');
  const labels = domain.split('.');
  if (labels.length < 2) throw new PolicyViolation('recipient_invalid');
  for (const label of labels) if (!LABEL_RE.test(label)) throw new PolicyViolation('recipient_invalid');
  if (!/^[a-z]{2,63}$/.test(labels[labels.length - 1])) throw new PolicyViolation('recipient_invalid');
  return email;
}

// "Display Name <addr@example.com>" or "addr@example.com".
// allowLocalhost is for Termux loopback mode ONLY (MAIL_ALLOW_LOCALHOST_SENDER=1):
// Mox's local test mode exempts just the domain "localhost" from its DNS check of
// the sender domain, so the offline end-to-end test sends as no-reply@localhost.
// Recipients are never relaxed.
export function parseFrom(value, { allowLocalhost = false } = {}) {
  if (typeof value !== 'string') throw new PolicyViolation('sender_invalid');
  const trimmed = value.trim();
  const open = trimmed.indexOf('<');
  const hasAngle = open !== -1 || trimmed.includes('>');
  if (hasAngle && (open < 0 || !trimmed.endsWith('>'))) throw new PolicyViolation('sender_invalid');
  const name = hasAngle ? trimmed.slice(0, open).trim().replace(/^"|"$/g, '').trim() : '';
  const address = hasAngle ? trimmed.slice(open + 1, -1) : trimmed;
  if (hasAngle && (!address || /[<>\s]/.test(address))) throw new PolicyViolation('sender_invalid');
  if (/[\r\n<>]/.test(name)) throw new PolicyViolation('sender_invalid');
  if (allowLocalhost && /^[a-z0-9._+-]{1,64}@localhost$/i.test(address)) return { name, address: address.toLowerCase() };
  return { name, address: normalizeRecipient(address) };
}

// ---- Sender identities (default deny) ------------------------------------
// The ONLY From values the relay will ever send are the exact "Name <address>"
// strings built here: the configured default sender (MAIL_FROM) plus the
// per-program identities that are BOTH listed in this table AND switched on with
// MAIL_SENDER_IDENTITIES. Nothing is derived from the payload: a payload `from` is
// compared byte-for-byte with the canonical string, so case, spacing, quoting or
// display-name variants are all refused. Adding a program means adding it here
// (reviewed code) and enabling it in deployment config; neither alone is enough.
// NOTE: this narrows WHAT may be sent as; WHO may use an identity is still the
// shared HMAC until per-sender keys exist (see docs/federation-mail-cloudflare.md).
export const SENDER_DOMAIN = 'mail.aifreedomtrust.com';
export const SENDER_IDENTITY_TABLE = Object.freeze({
  'no-reply': 'AI Freedom Trust Federation',
  booksmith: 'Booksmith AI',
  hermes: 'Hermes (AI Freedom Trust Federation)',
  mysterion: 'Mysterion (AI Freedom Trust Federation)',
  aetherion: 'Aetherion (AI Freedom Trust Federation)',
});

// "booksmith, hermes" -> ['booksmith','hermes']. Empty -> []. Unknown or duplicate
// names are a configuration error, so a typo can never silently widen the list.
export function parseEnabledIdentities(value) {
  const names = String(value || '').split(',').map((s) => s.trim()).filter(Boolean);
  const seen = new Set();
  for (const name of names) {
    if (!Object.hasOwn(SENDER_IDENTITY_TABLE, name)) throw new Error('MAIL_SENDER_IDENTITIES: unknown identity "' + name.slice(0, 40) + '"');
    if (seen.has(name)) throw new Error('MAIL_SENDER_IDENTITIES: duplicate identity "' + name + '"');
    seen.add(name);
  }
  return names;
}

// Map of canonical raw From string -> { raw, name, address, key }.
export function buildSenderIdentities(defaultSender, enabled = []) {
  const map = new Map();
  map.set(defaultSender.raw, { raw: defaultSender.raw, name: defaultSender.name, address: defaultSender.address, key: 'default' });
  for (const key of enabled) {
    if (!Object.hasOwn(SENDER_IDENTITY_TABLE, key)) throw new Error('unknown sender identity "' + String(key).slice(0, 40) + '"');
    // Extra identities only exist on the production sender domain (never localhost / test domains).
    if (!defaultSender.address.endsWith('@' + SENDER_DOMAIN)) throw new Error('sender identities require the default sender on ' + SENDER_DOMAIN);
    const address = key + '@' + SENDER_DOMAIN;
    if (address === defaultSender.address) continue; // the default is already allowed with its own display name
    const name = SENDER_IDENTITY_TABLE[key];
    const raw = name + ' <' + address + '>';
    map.set(raw, { raw, name, address, key });
  }
  return map;
}

export function normalizeBaseUrl(value) {
  let url;
  try { url = new URL(String(value)); } catch { throw new Error('MAIL_PUBLIC_BASE_URL is not a URL'); }
  if (url.protocol !== 'https:') throw new Error('MAIL_PUBLIC_BASE_URL must be https');
  if (url.username || url.password || url.search || url.hash) throw new Error('MAIL_PUBLIC_BASE_URL must be a plain origin/path');
  let end = url.pathname.length;
  while (end > 0 && url.pathname[end - 1] === '/') end--;
  const path = url.pathname.slice(0, end);
  return { origin: url.origin, path, prefix: `${url.origin}${path}/` };
}

// Anything that looks like a link, including scheme-less "www." forms.
const LINK_RE = /(?:[a-z][a-z0-9+.-]*:\/\/|www\.)[^\s<>"'`]+/gi;
// Any remaining scheme, e.g. "javascript:", "data:", "mailto:" or "http:" without slashes.
const SCHEME_RE = /\b(?:javascript|data|vbscript|file|ftp|mailto|https?):/gi;

export function extractLinks(text) {
  return String(text).match(LINK_RE) || [];
}

export function isAllowedLink(link, base) {
  let url;
  try { url = new URL(link); } catch { return false; }
  if (url.protocol !== 'https:') return false;
  if (url.username || url.password) return false;
  if (url.origin !== base.origin) return false;
  if (!link.startsWith(base.prefix)) return false;
  return `${url.origin}${url.pathname}`.startsWith(base.prefix);
}

// payload: parsed JSON from the gateway. Returns the normalised message.
export function validateMessage(payload, { sender, base, identities = null }) {
  if (!payload || typeof payload !== 'object' || Array.isArray(payload)) throw new PolicyViolation('body_not_object');
  const allowed = new Set(['from', 'to', 'subject', 'text']);
  for (const key of Object.keys(payload)) if (!allowed.has(key)) throw new PolicyViolation('unexpected_field');
  // Exactly one recipient: a single string address, no lists.
  if (typeof payload.to !== 'string' || /[,;\s]/.test(payload.to.trim())) throw new PolicyViolation('recipient_not_single');
  const to = normalizeRecipient(payload.to);
  // Exactly one sender, default deny: byte-identical to an allowed identity string.
  // No trimming, case folding or parsing of the payload value.
  const knownIdentities = identities || buildSenderIdentities(sender);
  const identity = typeof payload.from === 'string' ? knownIdentities.get(payload.from) : undefined;
  if (!identity) throw new PolicyViolation('sender_not_allowed');
  const subject = payload.subject;
  if (typeof subject !== 'string' || subject.length === 0 || subject.length > MAX_SUBJECT_CHARS) throw new PolicyViolation('subject_invalid');
  // eslint-disable-next-line no-control-regex
  if (/[\u0000-\u001f\u007f]/.test(subject)) throw new PolicyViolation('subject_invalid');
  const text = payload.text;
  if (typeof text !== 'string' || text.length === 0 || text.length > MAX_TEXT_CHARS) throw new PolicyViolation('text_invalid');
  // eslint-disable-next-line no-control-regex
  if (/[\u0000-\u0008\u000b\u000c\u000e-\u001f\u007f]/.test(text)) throw new PolicyViolation('text_invalid');
  if (/<\s*[a-z!/]/i.test(text)) throw new PolicyViolation('text_not_plain');
  const links = extractLinks(text);
  if (links.length === 0) throw new PolicyViolation('link_missing');
  if (links.length > 2) throw new PolicyViolation('link_count');
  for (const link of links) if (!isAllowedLink(link, base)) throw new PolicyViolation('link_not_allowed');
  // A scheme that is not part of an allowed link (e.g. "javascript:" or bare "http:").
  const residue = links.reduce((acc, link) => acc.split(link).join(' '), text);
  if (SCHEME_RE.test(residue)) { SCHEME_RE.lastIndex = 0; throw new PolicyViolation('link_not_allowed'); }
  SCHEME_RE.lastIndex = 0;
  if (/\b[a-z0-9-]+(?:\.[a-z0-9-]+)*\.(?:com|net|org|io|co|app|xyz|ru|cn|info|biz|top|link|click)\/\S*/i.test(residue)) {
    throw new PolicyViolation('link_not_allowed');
  }
  return { from: { name: identity.name, address: identity.address, raw: identity.raw }, to, subject, text };
}

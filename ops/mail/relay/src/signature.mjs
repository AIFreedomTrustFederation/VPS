// Verifies the gateway's `x-aift-signature` header.
//
// Producer (www.aifreedomtrust.com, .github/federation-mcp-candidate/src/email.mjs,
// FetchEmailSender + signWebhook): header `t=<unix seconds>,v1=<hex>` where
// v1 = HMAC-SHA256(secret, `${t}.${rawBody}`). The body is the exact bytes sent,
// so verification MUST use the raw request body, never a re-serialised object.
import { createHash, createHmac, timingSafeEqual } from 'node:crypto';

export const DEFAULT_WINDOW_PAST_S = 300;
export const DEFAULT_WINDOW_FUTURE_S = 60;

const HEADER_RE = /^t=(\d{1,12}),v1=([0-9a-f]{64})$/;

export class SignatureError extends Error {
  constructor(reason) {
    super(reason);
    this.name = 'SignatureError';
    this.reason = reason;
  }
}

export function parseSignatureHeader(value) {
  if (typeof value !== 'string' || value.length > 200) throw new SignatureError('signature_missing');
  const match = HEADER_RE.exec(value.trim());
  if (!match) throw new SignatureError('signature_malformed');
  return { timestamp: Number(match[1]), v1: match[2] };
}

export function computeV1(secret, timestamp, rawBody) {
  return createHmac('sha256', String(secret)).update(`${timestamp}.`).update(rawBody).digest('hex');
}

// secrets: array of current (and optionally next) secrets, to allow rotation
// without an outage. Returns { timestamp, nonce } on success; nonce is a hash
// of the signature value, used by the replay cache (never the body).
export function verifySignature({ header, rawBody, secrets, nowMs, windowPastS = DEFAULT_WINDOW_PAST_S, windowFutureS = DEFAULT_WINDOW_FUTURE_S }) {
  const { timestamp, v1 } = parseSignatureHeader(header);
  const given = Buffer.from(v1, 'hex');
  let ok = false;
  for (const secret of secrets) {
    if (!secret) continue;
    const expected = Buffer.from(computeV1(secret, timestamp, rawBody), 'hex');
    // Evaluate every secret so timing does not reveal which one matched.
    if (expected.length === given.length && timingSafeEqual(expected, given)) ok = true;
  }
  if (!ok) throw new SignatureError('signature_invalid');
  const nowS = Math.floor(nowMs / 1000);
  if (timestamp < nowS - windowPastS) throw new SignatureError('signature_stale');
  if (timestamp > nowS + windowFutureS) throw new SignatureError('signature_future');
  const nonce = createHash('sha256').update(v1).digest('hex');
  return { timestamp, nonce };
}

// Verifies the gateway's `x-aift-signature` header. Same contract as
// ops/mail/relay/src/signature.mjs, on Web Crypto:
//   header `t=<unix seconds>,v1=<hex>`, v1 = HMAC-SHA256(secret, `${t}.${rawBody}`)
// The body is the exact bytes sent; verification uses the raw bytes, never a re-serialised object.
import { hmacBytes, hexToBytes, sha256Hex, timingSafeEqualBytes } from './crypto.mjs';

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

// secrets: current (and optionally next) secret, so rotation needs no outage.
// rawBody: Uint8Array. Returns { timestamp, nonce }; nonce = sha256(v1), never the body.
export async function verifySignature({ header, rawBody, secrets, nowMs, windowPastS = DEFAULT_WINDOW_PAST_S, windowFutureS = DEFAULT_WINDOW_FUTURE_S }) {
  const { timestamp, v1 } = parseSignatureHeader(header);
  const given = hexToBytes(v1);
  let ok = false;
  for (const secret of secrets) {
    if (!secret) continue;
    const expected = await hmacBytes(secret, [`${timestamp}.`, rawBody]);
    // Evaluate every secret so timing does not reveal which one matched.
    if (timingSafeEqualBytes(expected, given)) ok = true;
  }
  if (!ok) throw new SignatureError('signature_invalid');
  const nowS = Math.floor(nowMs / 1000);
  if (timestamp < nowS - windowPastS) throw new SignatureError('signature_stale');
  if (timestamp > nowS + windowFutureS) throw new SignatureError('signature_future');
  return { timestamp, nonce: await sha256Hex(v1) };
}

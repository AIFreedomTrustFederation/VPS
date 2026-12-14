// Native node-to-node delivery: signs the same envelope the gateway sends and
// POSTs it to a receiving relay's /v1/deliver. A 409 replay from the receiver
// is treated as success (the message is already present), so an unanswered
// retry the receiver did persist is not reported as a failed send.
import { createHmac } from 'node:crypto';
import { computeV1 } from './signature.mjs';

export class NativeDeliveryError extends Error {
  constructor(reason, status = 502) {
    super(reason);
    this.name = 'NativeDeliveryError';
    this.status = status;
  }
}

export function signNative(secret, timestamp, rawBody) {
  return `t=${timestamp},v1=${computeV1(secret, timestamp, rawBody)}`;
}

export function matchNativeRoute(routes, recipient) {
  if (!Array.isArray(routes)) return null;
  const at = recipient.lastIndexOf('@');
  if (at < 0) return null;
  const domain = recipient.slice(at + 1).toLowerCase();
  return routes.find((route) => route.domain === domain) || null;
}

export async function deliverNative({
  route,
  message,
  fetchImpl = globalThis.fetch,
  timeoutMs = 5000,
  attempts = 3,
  sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms)),
  now = () => Date.now(),
} = {}) {
  if (!route) throw new NativeDeliveryError('no_route');
  const body = JSON.stringify({ from: route.from, to: message.to, subject: message.subject, text: message.text });
  let lastError;
  for (let attempt = 1; attempt <= attempts; attempt += 1) {
    const timestamp = Math.floor(now() / 1000);
    const header = signNative(route.secret, timestamp, body);
    try {
      const res = await fetchImpl(`${route.url}/v1/deliver`, {
        method: 'POST',
        headers: { 'content-type': 'application/json', 'x-aift-signature': header },
        body,
        signal: AbortSignal.timeout(timeoutMs),
      });
      if (res.status === 202) {
        const json = await res.json().catch(() => ({}));
        return { ok: true, duplicate: false, id: json.id || null };
      }
      if (res.status === 409) {
        const json = await res.json().catch(() => ({}));
        if (json.error === 'replay') return { ok: true, duplicate: true, id: json.id || null };
        lastError = new NativeDeliveryError('rejected', 409);
      } else {
        lastError = new NativeDeliveryError(`upstream_${res.status}`, res.status);
      }
    } catch (err) {
      lastError = new NativeDeliveryError(err?.name === 'AbortError' ? 'timeout' : 'unreachable', 502);
    }
    if (attempt < attempts) await sleep(attempt === 1 ? 0 : 100 * (attempt - 1));
  }
  throw lastError;
}

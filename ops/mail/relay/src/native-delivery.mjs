// Native node-to-node delivery: signs the same envelope the gateway sends and
// POSTs it to a receiving relay's /v1/deliver. Only a message-bound storage
// acknowledgment counts as success; a generic replay rejection never does.
import { createHash } from 'node:crypto';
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
  const expectedId = createHash('sha256').update(body).digest('hex');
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
        redirect: 'error',
      });
      if (res.status === 202 || res.status === 409) {
        const json = await res.json().catch(() => ({}));
        const matching = json?.id === expectedId && json?.stored === true && json?.delivery === 'native';
        const accepted = res.status === 202 && json?.status === 'accepted';
        const duplicate = res.status === 409 && json?.error === 'replay';
        if (matching && (accepted || duplicate)) return { ok: true, duplicate, id: expectedId };
        lastError = new NativeDeliveryError('unverified_storage_receipt', res.status);
      } else {
        await res.arrayBuffer().catch(() => {});
        lastError = new NativeDeliveryError(`upstream_${res.status}`, res.status);
      }
    } catch (err) {
      lastError = new NativeDeliveryError(err?.name === 'AbortError' ? 'timeout' : 'unreachable', 502);
    }
    if (attempt < attempts) await sleep(attempt === 1 ? 0 : 100 * (attempt - 1));
  }
  throw lastError;
}

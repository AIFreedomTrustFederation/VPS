// Native node-to-node delivery: signs the same envelope the gateway sends and
// POSTs it to a receiving relay's /v1/deliver. Only a message-bound storage
// acknowledgment counts as success; a generic replay rejection never does.
import { createHash } from 'node:crypto';
import { computeV1 } from './signature.mjs';
import { verifyStorageReceipt } from './native-receipt.mjs';
import { makeLeaseRequest, verifyLeaseGrant, makeLeaseProof } from './native-lease.mjs';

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
  enabled = () => true,
} = {}) {
  if (!route) throw new NativeDeliveryError('no_route');
  const body = JSON.stringify({ from: route.from, to: message.to, subject: message.subject, text: message.text });
  const expectedId = createHash('sha256').update(body).digest('hex');
  let lastError;
  for (let attempt = 1; attempt <= attempts; attempt += 1) {
    if (!enabled()) throw new NativeDeliveryError('relay_disabled', 503);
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
        const matching = json?.id === expectedId && json?.stored === true && json?.delivery === 'native' &&
          (!route.receiptPublicKey || verifyStorageReceipt(json, {id:expectedId, wireId:expectedId, recipient:message.to, nodeId:route.receiptNodeId, publicKey:route.receiptPublicKey}));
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

// Delivery of a queued native job. The receipt must bind the logical message id,
// the content digest of the exact bytes sent, the receiving endpoint and the
// authentication context; a generic or mismatched receipt never counts as
// delivered. 409 replay with a matching record is a duplicate success.
function boundReceipt(json, meta, route, recipient) {
  if (json?.stored !== true || json?.delivery !== 'native') return false;
  if (json.id !== meta.id || json.wireId !== meta.wireId) return false;
  if (route.receiptPublicKey) return verifyStorageReceipt(json,{id:meta.id,wireId:meta.wireId,recipient,nodeId:route.receiptNodeId,publicKey:route.receiptPublicKey});
  let host;
  try { host = new URL(route.url).host; } catch { return false; }
  return json.node === host && json.auth === 'hmac-v1';
}

export async function deliverOutboxJob(envelope, meta, { routes = [], fetchImpl = globalThis.fetch, timeoutMs = 5000, now = () => Date.now(), leaseIdentity = null, enabled = () => true } = {}) {
  const route = matchNativeRoute(routes, envelope.to);
  if (!route) return { ok: false, error: 'no_route' };
  const body = JSON.stringify(envelope);
  const leaseHeaders = {};
  if (!enabled()) return { ok: false, error: 'relay_disabled' };
  if (leaseIdentity) {
    if (!route.receiptPublicKey || !route.receiptNodeId) return { ok: false, error: 'lease_peer_unpinned' };
    try {
      const request = makeLeaseRequest({ sender: leaseIdentity.nodeId, receiver: route.receiptNodeId, id: meta.id, wireId: meta.wireId, privateKey: leaseIdentity.privateKey, now: now() });
      const response = await fetchImpl(`${route.url}/v1/lease`, {
        method: 'POST', headers: { 'content-type': 'application/json' }, body: JSON.stringify(request),
        signal: AbortSignal.timeout(timeoutMs), redirect: 'error',
      });
      if (response.status !== 200) return { ok: false, error: `lease_upstream_${response.status}` };
      const grant = await response.json();
      if (!verifyLeaseGrant(grant, { request, publicKey: route.receiptPublicKey, now: now() })) return { ok: false, error: 'lease_unverified' };
      leaseHeaders['x-aift-lease'] = Buffer.from(JSON.stringify(grant)).toString('base64url');
      leaseHeaders['x-aift-lease-proof'] = makeLeaseProof(grant, leaseIdentity.privateKey);
    } catch { return { ok: false, error: 'lease_unavailable' }; }
  }
  if (!enabled() || (meta.expiresAt !== undefined && now() >= meta.expiresAt)) return { ok: false, error: 'relay_disabled_or_expired' };
  const timestamp = Math.floor(now() / 1000);
  const header = signNative(route.secret, timestamp, body);
  let res;
  try {
    res = await fetchImpl(`${route.url}/v1/deliver`, {
      method: 'POST',
      headers: { 'content-type': 'application/json', 'x-aift-signature': header, ...leaseHeaders },
      body,
      signal: AbortSignal.timeout(timeoutMs),
      redirect: 'error',
    });
  } catch {
    return { ok: false, error: 'unreachable' };
  }
  const json = await res.json().catch(() => ({}));
  if (res.status === 409 && json.error === 'replay') {
    return boundReceipt(json, meta, route, envelope.to) ? { ok: true, id: json.id, wireId: json.wireId, node: json.node, auth: json.auth, ...(route.receiptPublicKey ? {receiptVersion:json.receiptVersion,nodeId:json.nodeId,recipient:json.recipient,signature:json.signature} : {}) } : { ok: false, error: 'unverified_receipt' };
  }
  if (res.status !== 202) return { ok: false, error: `upstream_${res.status}` };
  return boundReceipt(json, meta, route, envelope.to)
    ? { ok: true, id: json.id, wireId: json.wireId, node: json.node, auth: json.auth, ...(route.receiptPublicKey ? {receiptVersion:json.receiptVersion,nodeId:json.nodeId,recipient:json.recipient,signature:json.signature} : {}) }
    : { ok: false, error: 'unverified_receipt' };
}

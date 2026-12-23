// HTTP surface of the relay.
//   POST /v1/send              signed message from the Federation gateway
//   POST /v1/workload/send     message signed by an enrolled Federation program
//   POST /internal/mox-webhook outgoing-delivery events from the local Mox
//   GET  /healthz              liveness + non-sensitive state
import { randomBytes, timingSafeEqual, createHash } from 'node:crypto';
import { existsSync } from 'node:fs';
import { verifySignature, SignatureError } from './signature.mjs';
import { validateMessage, PolicyViolation } from './policy.mjs';
import { recipientDecision, dailyCap } from './limits.mjs';
import { MoxError } from './mox-client.mjs';
import { loadRegistry, verifyWorkloadRequest, RegistryError, WorkloadError, WORKLOAD_SEND_PATH } from './workload.mjs';

export const MAX_SEND_BODY_BYTES = 16 * 1024;
export const MAX_HOOK_BODY_BYTES = 64 * 1024;
export const MESSAGE_EXPIRY_MS = 45 * 60 * 1000;
const LOOPBACK = new Set(['127.0.0.1', '::1', '::ffff:127.0.0.1']);
// Mox events that mean "this address must not be mailed again".
const HARD_FAIL_EVENTS = new Set(['suppressed']);

class HttpError extends Error {
  constructor(status, reason) { super(reason); this.status = status; this.reason = reason; }
}

function safeEqual(a, b) {
  const ha = createHash('sha256').update(String(a)).digest();
  const hb = createHash('sha256').update(String(b)).digest();
  return timingSafeEqual(ha, hb) && String(a).length === String(b).length;
}

function readBody(req, limit) {
  return new Promise((resolve, reject) => {
    const declared = Number(req.headers['content-length']);
    if (Number.isFinite(declared) && declared > limit) { reject(new HttpError(413, 'body_too_large')); req.resume(); return; }
    const chunks = [];
    let size = 0;
    let failed = false;
    req.on('data', (chunk) => {
      if (failed) return;
      size += chunk.length;
      if (size > limit) { failed = true; reject(new HttpError(413, 'body_too_large')); return; }
      chunks.push(chunk);
    });
    req.on('end', () => { if (!failed) resolve(Buffer.concat(chunks)); });
    req.on('error', () => { if (!failed) { failed = true; reject(new HttpError(400, 'body_read_error')); } });
  });
}

function reply(res, status, body) {
  const json = JSON.stringify(body);
  res.writeHead(status, { 'content-type': 'application/json', 'cache-control': 'no-store', 'content-length': Buffer.byteLength(json) });
  res.end(json);
}

export function createRelay({ config, store, mox, logger, now = () => Date.now(), killSwitchFile = config.killSwitchFile }) {
  const isDisabled = () => config.disabled === true || Boolean(killSwitchFile && existsSync(killSwitchFile));

  async function handleSend(req, res, reqId) {
    const started = now();
    if (isDisabled()) { store.bump('rejected_disabled'); throw new HttpError(503, 'relay_disabled'); }
    if (!String(req.headers['content-type'] || '').toLowerCase().startsWith('application/json')) throw new HttpError(415, 'content_type');
    const raw = await readBody(req, MAX_SEND_BODY_BYTES);

    if (config.bearerToken) {
      const auth = String(req.headers.authorization || '');
      if (!safeEqual(auth, `Bearer ${config.bearerToken}`)) { store.bump('rejected_auth'); throw new HttpError(401, 'bearer_invalid'); }
    }
    let nonce;
    try {
      ({ nonce } = verifySignature({ header: req.headers['x-aift-signature'], rawBody: raw, secrets: config.hmacSecrets, nowMs: now() }));
    } catch (err) {
      if (err instanceof SignatureError) { store.bump('rejected_signature'); throw new HttpError(401, err.reason); }
      throw err;
    }
    if (store.seenNonce(nonce, now())) { store.bump('rejected_replay'); throw new HttpError(409, 'replay'); }

    let payload;
    try { payload = JSON.parse(raw.toString('utf8')); } catch { store.bump('rejected_policy'); throw new HttpError(400, 'body_not_json'); }
    let message;
    try {
      message = validateMessage(payload, { sender: config.sender, base: config.base });
    } catch (err) {
      if (err instanceof PolicyViolation) { store.bump('rejected_policy'); throw new HttpError(422, err.reason); }
      throw err;
    }
    return deliver({ message, sender: config.sender, nonce, bytes: raw.length, res, reqId, started });
  }

  // Same policy, caps, suppression and kill switch as the gateway path. The
  // sender, link base and daily cap come from the registry, never the payload.
  async function handleWorkloadSend(req, res, reqId) {
    const started = now();
    if (!config.workloadRegistryFile) throw new HttpError(404, 'not_found');
    if (isDisabled()) { store.bump('rejected_disabled'); throw new HttpError(503, 'relay_disabled'); }
    if (!String(req.headers['content-type'] || '').toLowerCase().startsWith('application/json')) throw new HttpError(415, 'content_type');
    const raw = await readBody(req, MAX_SEND_BODY_BYTES);
    let workload;
    let nonce;
    try {
      const registry = loadRegistry(config.workloadRegistryFile, { senderDomain: config.sender.address.split('@')[1] });
      ({ workload, nonce } = verifyWorkloadRequest({ header: req.headers['x-aift-workload'], rawBody: raw, registry, audience: config.workloadAudience, nowMs: now() }));
    } catch (err) {
      if (err instanceof RegistryError) {
        logger.log('workload', { reqId, result: 'registry_refused', reason: err.reason });
        throw new HttpError(503, 'workload_registry_unavailable');
      }
      if (err instanceof WorkloadError) {
        store.bump('rejected_workload');
        logger.log('workload', { reqId, result: 'rejected', reason: err.reason });
        throw new HttpError(401, 'workload_unauthorized');
      }
      throw err;
    }
    if (store.seenNonce(nonce, now())) { store.bump('rejected_replay'); throw new HttpError(409, 'replay'); }
    let message;
    try {
      message = validateMessage(JSON.parse(raw.toString('utf8')), { sender: workload.sender, base: workload.base });
    } catch (err) {
      store.bump('rejected_policy');
      if (err instanceof PolicyViolation) throw new HttpError(422, err.reason);
      if (err instanceof SyntaxError) throw new HttpError(400, 'body_not_json');
      throw err;
    }
    return deliver({ message, sender: workload.sender, nonce, bytes: raw.length, res, reqId, started, workload });
  }

  async function deliver({ message, sender, nonce, bytes, res, reqId, started, workload = null }) {
    const rcpt = store.recipientHash(message.to);
    const rcptShort = rcpt.slice(0, 12);
    // Remember the signature before any await so a concurrent duplicate is refused.
    store.rememberNonce(nonce, now());

    if (store.isSuppressed(rcpt)) {
      // Same answer as a real send: the gateway's account flows stay
      // enumeration-resistant. No delivery is attempted.
      store.bump('suppressed');
      store.save();
      logger.log('send', { reqId, result: 'suppressed', rcpt: rcptShort, bytes });
      return reply(res, 202, { status: 'accepted', id: reqId });
    }
    const limited = recipientDecision(store.recentSends(rcpt, now()), now());
    if (limited) {
      store.bump(`rejected_${limited}`);
      store.save();
      throw new HttpError(429, limited);
    }
    const cap = dailyCap(now(), { warmupStart: config.warmupStart, steadyCap: config.steadyDailyCap });
    if (store.sentToday(now()) >= cap) {
      store.bump('rejected_daily_cap');
      store.save();
      logger.log('send', { reqId, result: 'rejected', reason: 'daily_cap', cap, rcpt: rcptShort });
      throw new HttpError(429, 'daily_cap');
    }
    if (workload && store.workloadSentToday(workload.id, now()) >= workload.dailyCap) {
      store.bump('rejected_workload_cap');
      store.save();
      throw new HttpError(429, 'workload_daily_cap');
    }
    // Reserve the slot before the handoff; a failed handoff still counts, which
    // errs on the side of sending less.
    store.recordSend(rcpt, now());
    if (workload) store.recordWorkloadSend(workload.id, now());
    store.save();

    let queueMsgId;
    try {
      ({ queueMsgId } = await mox.send({ from: sender, to: message.to, subject: message.subject, text: message.text, relayId: reqId }));
    } catch (err) {
      const reason = err instanceof MoxError ? err.reason : 'mox_error';
      store.bump('handoff_failed');
      store.save();
      logger.log('send', { reqId, result: 'handoff_failed', reason, rcpt: rcptShort, ms: now() - started });
      throw new HttpError(502, 'upstream_unavailable');
    }
    store.trackPending(queueMsgId, rcpt, now());
    store.bump('queued');
    store.save();
    logger.log('send', { reqId, result: 'queued', queue: queueMsgId, rcpt: rcptShort, bytes, ms: now() - started });
    return reply(res, 202, { status: 'accepted', id: reqId });
  }

  async function handleHook(req, res, reqId) {
    // Only the local Mox may call this. Mox's public reverse proxy (WebForward)
    // also connects from loopback but always adds X-Forwarded-For, so such
    // requests are refused here, in addition to the bearer check.
    if (!LOOPBACK.has(req.socket.remoteAddress) || req.headers['x-forwarded-for'] !== undefined) throw new HttpError(403, 'hook_forbidden');
    if (!config.webhookToken || !safeEqual(String(req.headers.authorization || ''), `Bearer ${config.webhookToken}`)) throw new HttpError(401, 'hook_auth');
    const raw = await readBody(req, MAX_HOOK_BODY_BYTES);
    let hook;
    try { hook = JSON.parse(raw.toString('utf8')); } catch { throw new HttpError(400, 'hook_not_json'); }
    const event = typeof hook?.Event === 'string' ? hook.Event : '';
    const queue = Number(hook?.QueueMsgID);
    const pending = Number.isInteger(queue) ? store.pending(queue) : null;
    const code = Number(hook?.SMTPCode) || 0;
    const enhanced = typeof hook?.SMTPEnhancedCode === 'string' ? hook.SMTPEnhancedCode : '';
    let result = 'ignored';
    if (pending) {
      const permanent = HARD_FAIL_EVENTS.has(event) || (event === 'failed' && (hook.Suppressing === true || code >= 500 || enhanced.startsWith('5.')));
      if (permanent) {
        store.suppress(pending.r, event === 'suppressed' ? 'mox_suppressed' : `hard_bounce_${code || 'dsn'}`, now());
        result = 'suppressed';
      } else {
        result = event || 'unknown';
      }
      if (event === 'delivered' && pending.s === 'expired') store.bump('delivered_after_expiry');
      if (['delivered', 'failed', 'suppressed', 'canceled'].includes(event)) pending.s = event;
    }
    store.bump(`hook_${/^[a-z]{1,16}$/.test(event) ? event : 'unknown'}`);
    store.save();
    // Mox webhooks carry Subject and Error text; neither is logged.
    logger.log('hook', { reqId, result, code, queue: Number.isInteger(queue) ? queue : -1, rcpt: pending ? pending.r.slice(0, 12) : '' });
    return reply(res, 200, { status: 'ok' });
  }

  function handleHealth(res) {
    const cap = dailyCap(now(), { warmupStart: config.warmupStart, steadyCap: config.steadyDailyCap });
    return reply(res, 200, {
      status: isDisabled() ? 'disabled' : 'ok',
      disabled: isDisabled(),
      sentToday: store.sentToday(now()),
      dailyCap: cap,
      suppressed: Object.keys(store.state.suppression).length,
      counters: store.state.counters,
    });
  }

  // Marks messages that Mox still holds after the 45-minute window as expired.
  // The one-time links inside are dead by then (gateway TTL 30 minutes). The
  // matching Mox queue entries are dropped by ops/mail/scripts/aift-mail-expire-queue.sh.
  function sweep() {
    const t = now();
    let expired = 0;
    for (const p of Object.values(store.state.pending)) {
      if (p.s === 'queued' && p.at <= t - MESSAGE_EXPIRY_MS) { p.s = 'expired'; expired += 1; }
    }
    if (expired) store.bump('expired', expired);
    store.prune(t);
    store.save();
    if (expired) logger.log('sweep', { result: 'expired', count: expired });
    return expired;
  }

  async function handler(req, res) {
    const reqId = randomBytes(8).toString('hex');
    const path = String(req.url || '').split('?')[0];
    try {
      if (path === '/v1/send' && req.method === 'POST') return await handleSend(req, res, reqId);
      if (path === WORKLOAD_SEND_PATH && req.method === 'POST') return await handleWorkloadSend(req, res, reqId);
      if (path === '/internal/mox-webhook' && req.method === 'POST') return await handleHook(req, res, reqId);
      if (path === '/healthz' && req.method === 'GET') return handleHealth(res);
      throw new HttpError(404, 'not_found');
    } catch (err) {
      const status = err instanceof HttpError ? err.status : 500;
      const reason = err instanceof HttpError ? err.reason : 'internal_error';
      if (status >= 500 || status === 401 || status === 409 || status === 422 || status === 429) {
        logger.log('reject', { reqId, status, reason });
      }
      if (!res.headersSent) reply(res, status, { error: reason, id: reqId });
      else res.end();
    }
  }

  return { handler, sweep, isDisabled };
}

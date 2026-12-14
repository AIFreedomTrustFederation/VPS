// HTTP surface of the relay.
//   POST /v1/send              signed message from the Federation gateway
//   POST /v1/deliver           signed native delivery from another Federation node
//   POST /internal/mox-webhook outgoing-delivery events from the local Mox
//   GET  /v1/mailbox           authenticated recipient mailbox view
//   GET  /v1/mailbox/ui        read-only viewer shell (no message data)
//   GET  /v1/mailbox/ui.js     viewer render/fetch module (no message data)
//   GET  /v1/mailbox/ui-main.js viewer browser wiring (no message data)
//   GET  /healthz              liveness + non-sensitive state
import { randomBytes, timingSafeEqual, createHash, randomUUID } from 'node:crypto';
import { signStorageReceipt } from './native-receipt.mjs';
import { LeaseError } from './native-lease.mjs';
import { existsSync, readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, join } from 'node:path';
import { verifySignature, SignatureError } from './signature.mjs';
import { validateMessage, PolicyViolation } from './policy.mjs';
import { recipientDecision, dailyCap } from './limits.mjs';
import { MoxError } from './mox-client.mjs';
import { deliverNative, matchNativeRoute, NativeDeliveryError } from './native-delivery.mjs';

export const MAX_SEND_BODY_BYTES = 16 * 1024;
export const MAX_HOOK_BODY_BYTES = 64 * 1024;
export const MESSAGE_EXPIRY_MS = 45 * 60 * 1000;
const LOOPBACK = new Set(['127.0.0.1', '::1', '::ffff:127.0.0.1']);
// Mox events that mean "this address must not be mailed again".
const HARD_FAIL_EVENTS = new Set(['suppressed']);

// Read-only viewer assets for the mailbox slice. These files carry no message
// data; the authenticated API is the only path to message bodies.
const UI_DIR = join(dirname(fileURLToPath(import.meta.url)), '..', 'ui');
function readUiAsset(file) {
  try { return readFileSync(join(UI_DIR, file), 'utf8'); }
  catch { return null; }
}
const UI_ASSETS = new Map([
  ['/v1/mailbox/ui', { type: 'text/html; charset=utf-8', body: readUiAsset('mailbox-ui.html') }],
  ['/v1/mailbox/ui.js', { type: 'text/javascript; charset=utf-8', body: readUiAsset('mailbox-ui.js') }],
  ['/v1/mailbox/ui-main.js', { type: 'text/javascript; charset=utf-8', body: readUiAsset('mailbox-ui-main.js') }],
]);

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

export function createRelay({
  config, store, mox, logger, mailbox = null, outbox = null, deliverJob = null, leaseAuthority = null, now = () => Date.now(),
  killSwitchFile = config.killSwitchFile, nativeSleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms)),
}) {
  if (config.requireLeases && (!leaseAuthority || ((config.nativeRoutes || []).length && (!outbox || !deliverJob)))) throw new Error('strict lease runtime unavailable');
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
    const replay = store.seenNonce(nonce, now());

    let payload;
    try { payload = JSON.parse(raw.toString('utf8')); } catch { store.bump('rejected_policy'); throw new HttpError(400, 'body_not_json'); }
    let message;
    try {
      message = validateMessage(payload, { sender: config.sender, base: config.base, allowAdmissionId: true });
    } catch (err) {
      if (err instanceof PolicyViolation) { store.bump('rejected_policy'); throw new HttpError(422, err.reason); }
      throw err;
    }

    if (isDisabled()) throw new HttpError(503, 'relay_disabled');
    const rcpt = store.recipientHash(message.to);
    const rcptShort = rcpt.slice(0, 12);
    if (payload.requestId !== undefined) {
      const route = matchNativeRoute(config.nativeRoutes || [], message.to);
      if (!route || !outbox || !deliverJob) throw new HttpError(422, 'admission_requires_native_queue');
      const expiresAt = payload.requestCreatedAt + MESSAGE_EXPIRY_MS;
      if (payload.requestCreatedAt > now() + 60_000 || expiresAt <= now()) throw new HttpError(409, 'admission_expired');
      const key = store.admissionKey(payload.requestId), digest = store.admissionDigest(raw, route);
      let reservation = store.nativeAdmission(key);
      if (reservation && reservation.digest !== digest) throw new HttpError(409, 'admission_conflict');
      if (store.isSuppressed(rcpt)) return reply(res, 202, {status:'accepted',id:reqId});
      if (!reservation) {
        if (replay) throw new HttpError(409, 'replay');
        const limited = recipientDecision(store.recentSends(rcpt, now()), now());
        if (limited) throw new HttpError(429, limited);
        if (store.sentToday(now()) >= dailyCap(now(), {warmupStart:config.warmupStart,steadyCap:config.steadyDailyCap})) throw new HttpError(429, 'daily_cap');
        reservation = store.reserveNativeAdmission({key,digest,expiresAt,rcpt,nonce,nowMs:now()});
      }
      // Re-save before creating a job, including after an earlier failed fsync.
      store.save();
      const id = reservation.id;
      let job = outbox.get(id);
      if (!job) {
        if (reservation.admitted) throw new HttpError(409, 'admission_record_unavailable');
        try { job = outbox.enqueue({id,from:route.from || config.sender.raw,to:message.to,subject:message.subject,text:message.text,expiresAt:reservation.expiresAt}); }
        catch { throw new HttpError(503, 'outbox_unavailable'); }
      }
      store.markNativeAdmitted(key);
      if (job.state === 'queued') {
        try { await outbox.drainOnce({deliver:deliverJob,onlyId:id,maxJobs:1,enabled:()=>!isDisabled()}); } catch { /* leave durable retry */ }
      }
      const current = outbox.get(id);
      if (!current) throw new HttpError(409, 'admission_record_unavailable');
      return reply(res,202,{status:'accepted',id,wireId:job.wireId,delivery:current.state==='delivered'?'native':current.state==='expired'?'expired':'pending'});
    }
    if (replay) { store.bump('rejected_replay'); throw new HttpError(409, 'replay'); }
    // Remember the signature before any await so a concurrent duplicate is refused.
    store.rememberNonce(nonce, now());

    if (store.isSuppressed(rcpt)) {
      // Same answer as a real send: the gateway's account flows stay
      // enumeration-resistant. No delivery is attempted.
      store.bump('suppressed');
      store.save();
      logger.log('send', { reqId, result: 'suppressed', rcpt: rcptShort, bytes: raw.length });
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
    // Native node-to-node recipients never fall back to the local Mox: an
    // unreachable mailbox node is a hard failure, not a silent SMTP detour.
    const route = matchNativeRoute(config.nativeRoutes || [], message.to);
    if (route) {
      // Reserve the slot before the handoff; a failed handoff still counts, which
      // errs on the side of sending less.
      store.recordSend(rcpt, now());
      store.save();
      if (outbox && deliverJob) {
        // Native V2: persistent logical id, encrypted durable queue, pending
        // state and automatic scheduled retry. The envelope carries the id so
        // a retry reuses the original identifier and content.
        const id = randomUUID();
        const envelope = { id, from: route.from || config.sender.raw, to: message.to, subject: message.subject, text: message.text };
        const expiresAt = now() + 45 * 60 * 1000;
        let job;
        try {
          job = outbox.enqueue({ ...envelope, expiresAt, id });
        } catch (err) {
          store.bump('outbox_rejected');
          store.save();
          logger.log('send', { reqId, result: 'outbox_rejected', reason: String(err?.message || err).slice(0, 120) });
          throw new HttpError(503, 'outbox_unavailable');
        }
        let delivered = false;
        try {
          const outcome = await outbox.drainOnce({ deliver: deliverJob, onlyId: id, maxJobs: 1, enabled: () => !isDisabled() });
          delivered = outcome.delivered === 1;
        } catch {
          delivered = false;
        }
        const stored = outbox.get(id);
        if (stored?.state === 'delivered') {
          store.bump('outbox_delivered');
          store.save();
          logger.log('send', { reqId, result: 'outbox_delivered', id, delivery: 'native', ms: now() - started });
          return reply(res, 202, { status: 'accepted', id, wireId: job.wireId, delivery: 'native' });
        }
        store.bump('outbox_queued');
        store.save();
        logger.log('send', { reqId, result: 'outbox_queued', id, delivery: 'native', pending: true, ms: now() - started });
        return reply(res, 202, { status: 'accepted', id, wireId: job.wireId, delivery: 'pending' });
      }
      try {
        const out = await deliverNative({
          route: { ...route, from: route.from || config.sender.raw },
          message: { to: message.to, subject: message.subject, text: message.text },
          sleep: nativeSleep,
          enabled: () => !isDisabled(),
          now,
        });
        store.bump(out.duplicate ? 'native_duplicate' : 'native_delivered');
        store.save();
        logger.log('send', { reqId, result: out.duplicate ? 'native_duplicate' : 'native_delivered', delivery: 'native', id: out.id, ms: now() - started });
        return reply(res, 202, { status: 'accepted', id: out.id || reqId, delivery: 'native' });
      } catch (err) {
        store.bump('handoff_failed');
        store.save();
        const reason = err instanceof NativeDeliveryError ? `native_${err.status}` : 'native_error';
        logger.log('send', { reqId, result: 'handoff_failed', reason, ms: now() - started });
        throw new HttpError(502, 'upstream_unavailable');
      }
    }
    // Reserve the slot before the handoff; a failed handoff still counts, which
    // errs on the side of sending less.
    store.recordSend(rcpt, now());
    store.save();

    if (isDisabled()) throw new HttpError(503, 'relay_disabled');
    let queueMsgId;
    try {
      ({ queueMsgId } = await mox.send({ from: config.sender, to: message.to, subject: message.subject, text: message.text, relayId: reqId }));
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
    logger.log('send', { reqId, result: 'queued', queue: queueMsgId, rcpt: rcptShort, bytes: raw.length, ms: now() - started });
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

  // Inbound native delivery: the same signed envelope and policy as the gateway
  // path, persisted to the recipient's mailbox instead of handed to Mox.
  async function handleLease(req, res) {
    if (!config.requireLeases || !leaseAuthority) throw new HttpError(404, 'not_found');
    if (isDisabled()) throw new HttpError(503, 'relay_disabled');
    if (!String(req.headers['content-type'] || '').toLowerCase().startsWith('application/json')) throw new HttpError(415, 'content_type');
    const raw = await readBody(req, 4096);
    let request;
    try { request = JSON.parse(raw.toString('utf8')); } catch { throw new HttpError(400, 'body_not_json'); }
    if (isDisabled()) throw new HttpError(503, 'relay_disabled');
    try { return reply(res, 200, leaseAuthority.issue(request)); }
    catch (err) { if (err instanceof LeaseError) throw new HttpError(err.status, err.reason); throw err; }
  }

  async function handleDeliver(req, res, reqId) {
    const started = now();
    if (isDisabled()) { store.bump('rejected_disabled'); throw new HttpError(503, 'relay_disabled'); }
    if (!mailbox || !mailbox.enabled) { store.bump('rejected_no_mailbox'); store.save(); throw new HttpError(503, 'mailbox_unavailable'); }
    if (!String(req.headers['content-type'] || '').toLowerCase().startsWith('application/json')) throw new HttpError(415, 'content_type');
    const raw = await readBody(req, MAX_SEND_BODY_BYTES);
    let nonce;
    try {
      ({ nonce } = verifySignature({ header: req.headers['x-aift-signature'], rawBody: raw, secrets: config.hmacSecrets, nowMs: now() }));
    } catch (err) {
      if (err instanceof SignatureError) { store.bump('rejected_signature'); throw new HttpError(401, err.reason); }
      throw err;
    }
    let payload;
    try { payload = JSON.parse(raw.toString('utf8')); } catch { store.bump('rejected_policy'); throw new HttpError(400, 'body_not_json'); }
    let message;
    try {
      message = validateMessage(payload, { sender: config.sender, base: config.base, allowNativeId: true });
    } catch (err) {
      if (err instanceof PolicyViolation) { store.bump('rejected_policy'); throw new HttpError(422, err.reason); }
      throw err;
    }
    if (isDisabled()) throw new HttpError(503, 'relay_disabled');
    const wireId = createHash('sha256').update(raw).digest('hex');
    const logicalId = typeof payload.id === 'string' && /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(payload.id) ? payload.id : wireId;
    const record = { id: logicalId, wireId, from: payload.from, to: message.to, subject: message.subject, text: message.text, receivedAt: now(), bytes: raw.length };
    const storedMatches = () => {
      const saved = mailbox.get(logicalId);
      return Boolean(saved && ['id', 'wireId', 'from', 'to', 'subject', 'text', 'bytes'].every((key) => saved[key] === record[key]));
    };
    const receipt = () => ({ id: logicalId, wireId, node: String(req.headers.host || ''), auth: 'hmac-v1',
      ...(config.receiptPrivateKey ? signStorageReceipt({ id: logicalId, wireId, recipient: message.to, nodeId: config.receiptNodeId, privateKey: config.receiptPrivateKey }) : {}) });
    const duplicateReceipt = () => {
      store.bump('rejected_replay');
      store.save();
      logger.log('deliver', { reqId, result: 'duplicate', id: logicalId });
      return { status: 409, body: { error: 'replay', ...receipt(), delivery: 'native', stored: true } };
    };
    const storeDelivery = () => {
    // A nonce alone is never evidence of storage. Only acknowledge a matching
    // readable mailbox record. Missing or corrupt records fail closed.
    if (store.seenNonce(nonce, now())) {
      if (storedMatches()) return duplicateReceipt();
      store.bump('rejected_replay');
      throw new HttpError(409, 'replay');
    }
    const result = mailbox.put(logicalId, record);
    if (!storedMatches()) throw new HttpError(503, 'mailbox_integrity');
    store.rememberNonce(nonce, now());
    if (result.duplicate) return duplicateReceipt();
    store.bump('native_delivered');
    store.save();
    logger.log('deliver', { reqId, result: 'accepted', id: logicalId, ms: now() - started });
    return { status: 202, body: { status: 'accepted', ...receipt(), delivery: 'native', stored: true } };
    };
    // In strict mode neither replay acknowledgments nor new writes can bypass
    // the receiver's current, authenticated fence. Commit authority before HTTP response.
    let result;
    if (config.requireLeases) {
      const encoded = req.headers['x-aift-lease'];
      const proof = req.headers['x-aift-lease-proof'];
      if (typeof encoded !== 'string' || encoded.length > 4096 || !/^[A-Za-z0-9_-]+$/.test(encoded)) throw new HttpError(401, 'lease_required');
      let grant;
      try { grant = JSON.parse(Buffer.from(encoded, 'base64url').toString('utf8')); } catch { throw new HttpError(401, 'lease_required'); }
      try { result = leaseAuthority.use(grant, proof, { id: logicalId, wireId }, storeDelivery); }
      catch (err) { if (err instanceof LeaseError) throw new HttpError(err.status, err.reason); throw err; }
    } else {
      result = storeDelivery();
    }
    return reply(res, result.status, result.body);
  }

  function handleMailbox(req, res) {
    if (!mailbox || !mailbox.enabled || !config.mailboxToken) throw new HttpError(404, 'not_found');
    const auth = String(req.headers.authorization || '');
    if (!safeEqual(auth, `Bearer ${config.mailboxToken}`)) throw new HttpError(401, 'mailbox_auth');
    const url = new URL(req.url || '/', 'http://localhost');
    const messages = mailbox.list(Number(url.searchParams.get('limit') || 50));
    return reply(res, 200, { status: 'ok', count: messages.length, messages });
  }

  function handleHealth(res) {
    const cap = dailyCap(now(), { warmupStart: config.warmupStart, steadyCap: config.steadyDailyCap });
    return reply(res, 200, {
      status: isDisabled() ? 'disabled' : 'ok',
      disabled: isDisabled(),
      sentToday: store.sentToday(now()),
      dailyCap: cap,
      suppressed: Object.keys(store.state.suppression).length,
      mailbox: mailbox ? mailbox.enabled : false,
      nativeRoutes: (config.nativeRoutes || []).length,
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
      if (path === '/v1/lease' && req.method === 'POST') return await handleLease(req, res);
      if (path === '/v1/deliver' && req.method === 'POST') return await handleDeliver(req, res, reqId);
      if (path === '/internal/mox-webhook' && req.method === 'POST') return await handleHook(req, res, reqId);
      if (path === '/v1/mailbox' && req.method === 'GET') return handleMailbox(req, res);
      const ui = UI_ASSETS.get(path);
      if (ui && req.method === 'GET') {
        if (ui.body === null) throw new HttpError(503, 'ui_unavailable');
        res.writeHead(200, { 'content-type': ui.type, 'cache-control': 'no-store', 'content-length': Buffer.byteLength(ui.body) });
        return res.end(ui.body);
      }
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

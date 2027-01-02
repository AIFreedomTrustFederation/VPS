// POST /v1/send: the ported relay. Same order of checks and same status codes as
// ops/mail/relay/src/app.mjs, with the Mox hand-off replaced by the Email Service
// `send_email` binding:
//   kill switch -> content type -> size -> HMAC + timestamp -> replay -> JSON -> policy
//   -> suppression -> per-recipient caps -> daily cap -> send (plain text only)
import { verifySignature, SignatureError } from './signature.mjs';
import { validateMessage, PolicyViolation } from './policy.mjs';
import { recipientDecision, dailyCap } from './limits.mjs';
import { MailStore } from './store.mjs';

export const MAX_SEND_BODY_BYTES = 16 * 1024;
// Email Service errors that mean "this recipient cannot be mailed from this account".
const RECIPIENT_REFUSED = new Set(['E_RECIPIENT_PLAN_RESTRICTED', 'E_RECIPIENT_NOT_ALLOWED']);
const PROVIDER_LIMIT = new Set(['E_DAILY_LIMIT_EXCEEDED', 'E_RATE_LIMIT_EXCEEDED']);

class HttpError extends Error {
  constructor(status, reason) { super(reason); this.status = status; this.reason = reason; }
}

function json(status, body) {
  return new Response(JSON.stringify(body), { status, headers: { 'content-type': 'application/json', 'cache-control': 'no-store' } });
}

async function readBody(request, limit) {
  const declared = Number(request.headers.get('content-length'));
  if (Number.isFinite(declared) && declared > limit) throw new HttpError(413, 'body_too_large');
  const buf = new Uint8Array(await request.arrayBuffer());
  if (buf.length > limit) throw new HttpError(413, 'body_too_large');
  return buf;
}

function randomId() {
  const b = new Uint8Array(8);
  crypto.getRandomValues(b);
  return [...b].map((x) => x.toString(16).padStart(2, '0')).join('');
}

export function createRelay({ config, db, email, log = () => {}, now = () => Date.now() }) {
  const store = new MailStore({ db, hashKey: config.hashKey });

  async function handleSend(request, reqId) {
    const started = now();
    if (config.disabled || (await store.isDisabled())) { await store.bump('rejected_disabled'); throw new HttpError(503, 'relay_disabled'); }
    if (!String(request.headers.get('content-type') || '').toLowerCase().startsWith('application/json')) throw new HttpError(415, 'content_type');
    const raw = await readBody(request, MAX_SEND_BODY_BYTES);

    // Parse only the bounded body to select a credential. No sender is trusted
    // until the signature over the exact same raw bytes and policy both pass.
    let payload;
    let malformed = false;
    try { payload = JSON.parse(new TextDecoder().decode(raw)); } catch { malformed = true; }
    const selected = config.identities?.get(payload?.from);
    const secrets = selected && selected.key !== 'default'
      ? (config.senderHmacSecrets?.get(selected.key) || [])
      : config.hmacSecrets;
    let nonce;
    try {
      ({ nonce } = await verifySignature({ header: request.headers.get('x-aift-signature'), rawBody: raw, secrets, nowMs: now() }));
    } catch (err) {
      if (err instanceof SignatureError) { await store.bump('rejected_signature'); throw new HttpError(401, err.reason); }
      throw err;
    }
    // One atomic INSERT: a concurrent duplicate loses the race and is refused.
    if (!(await store.claimNonce(nonce, now()))) { await store.bump('rejected_replay'); throw new HttpError(409, 'replay'); }

    if (malformed) { await store.bump('rejected_policy'); throw new HttpError(400, 'body_not_json'); }
    let message;
    try {
      message = validateMessage(payload, { sender: config.sender, base: config.base, identities: config.identities });
    } catch (err) {
      if (err instanceof PolicyViolation) { await store.bump('rejected_policy'); throw new HttpError(422, err.reason); }
      throw err;
    }

    const rcpt = await store.recipientHash(message.to);
    const rcptShort = rcpt.slice(0, 12);
    if (await store.isSuppressed(rcpt)) {
      // Same answer as a real send, so account flows stay enumeration-resistant.
      await store.bump('suppressed');
      log('send', { reqId, result: 'suppressed', rcpt: rcptShort });
      return json(202, { status: 'accepted', id: reqId });
    }
    const limited = recipientDecision(await store.recentSends(rcpt, now()), now());
    if (limited) { await store.bump(`rejected_${limited}`); throw new HttpError(429, limited); }
    const cap = dailyCap(now(), { warmupStart: config.warmupStart, steadyCap: config.steadyDailyCap });
    if (!(await store.reserveDaily(now(), cap))) {
      await store.bump('rejected_daily_cap');
      log('send', { reqId, result: 'rejected', reason: 'daily_cap', cap, rcpt: rcptShort });
      throw new HttpError(429, 'daily_cap');
    }
    // The slot is reserved before the hand-off; a failed hand-off still counts (errs on sending less).
    await store.recordSend(rcpt, now());

    try {
      await email.send({
        from: message.from.name ? { email: message.from.address, name: message.from.name } : message.from.address,
        to: message.to,
        subject: message.subject,
        text: message.text,
      });
    } catch (err) {
      const code = err && typeof err === 'object' && 'code' in err ? String(err.code) : '';
      if (RECIPIENT_REFUSED.has(code) || code === 'E_RECIPIENT_SUPPRESSED') {
        // Free plan: only verified destination addresses can be mailed. Answer like a real send.
        if (code === 'E_RECIPIENT_SUPPRESSED') await store.suppress(rcpt, 'provider_suppressed', now());
        await store.bump(code === 'E_RECIPIENT_SUPPRESSED' ? 'suppressed' : 'recipient_refused');
        log('send', { reqId, result: 'recipient_refused', code, rcpt: rcptShort, ms: now() - started });
        return json(202, { status: 'accepted', id: reqId });
      }
      if (PROVIDER_LIMIT.has(code)) {
        await store.bump('provider_limit');
        log('send', { reqId, result: 'provider_limit', code, rcpt: rcptShort });
        throw new HttpError(429, 'provider_limit');
      }
      if (code === 'E_ACCOUNT_SUSPENDED') { await store.bump('provider_suspended'); throw new HttpError(503, 'provider_suspended'); }
      await store.bump('handoff_failed');
      log('send', { reqId, result: 'handoff_failed', code: code || 'unknown', rcpt: rcptShort, ms: now() - started });
      throw new HttpError(502, 'upstream_unavailable');
    }
    await store.bump('queued');
    log('send', { reqId, result: 'queued', rcpt: rcptShort, bytes: raw.length, ms: now() - started });
    return json(202, { status: 'accepted', id: reqId });
  }

  async function fetch(request) {
    const reqId = randomId();
    const path = new URL(request.url).pathname;
    try {
      if (path === '/v1/send' && request.method === 'POST') return await handleSend(request, reqId);
      if (path === '/healthz' && request.method === 'GET') {
        const disabled = config.disabled || (await store.isDisabled());
        return json(200, { status: disabled ? 'disabled' : 'ok' });
      }
      throw new HttpError(404, 'not_found');
    } catch (err) {
      const status = err instanceof HttpError ? err.status : 500;
      const reason = err instanceof HttpError ? err.reason : 'internal_error';
      if (status >= 500 || status === 401 || status === 409 || status === 422 || status === 429) log('reject', { reqId, status, reason });
      return json(status, { error: reason, id: reqId });
    }
  }

  return { fetch, store };
}

// Email Routing -> Email Worker (`email()` handler). Deliberately small: it must stay inside the
// Workers Free 10 ms CPU limit, so it does NOT parse MIME. It checks the recipient against an
// allowlist, records metadata only (no sender address, subject or body), and forwards the
// untouched message to one VERIFIED destination address.
// Docs: https://developers.cloudflare.com/email-service/api/route-emails/email-handler/
export const MAX_INBOUND_BYTES = 10 * 1024 * 1024;

function listFrom(value) {
  return String(value || '').split(',').map((s) => s.trim().toLowerCase()).filter(Boolean);
}

export async function handleInbound(message, env, { now = () => Date.now(), log = () => {} } = {}) {
  const to = String(message.to || '').toLowerCase();
  const fromDomain = String(message.from || '').toLowerCase().split('@').pop().slice(0, 100) || 'unknown';
  const auth = String(message.headers?.get?.('authentication-results') || '').slice(0, 300);
  const size = Number(message.rawSize) || 0;
  const target = String(env.MAIL_FORWARD_TO || '').trim();

  let action;
  if (!listFrom(env.MAIL_INBOUND_ADDRESSES).includes(to)) {
    action = 'rejected_unknown';
    message.setReject('Address does not exist');
  } else if (size > MAX_INBOUND_BYTES) {
    action = 'rejected_size';
    message.setReject('Message too large');
  } else if (!target) {
    action = 'rejected_no_target';
    message.setReject('Mailbox unavailable');
  } else {
    action = 'forwarded';
  }
  try {
    await env.DB.prepare('INSERT INTO inbound (at, to_addr, from_domain, size, auth, action) VALUES (?1, ?2, ?3, ?4, ?5, ?6)')
      .bind(now(), to, fromDomain, size, auth, action).run();
  } catch (err) {
    log('inbound_record_failed', { action });
  }
  if (action === 'forwarded') await message.forward(target);
  log('inbound', { action, size });
  return action;
}

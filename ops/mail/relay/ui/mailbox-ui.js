// AetherPost mailbox viewer: pure rendering and API client for the slice.
// No DOM access at import time, so this module can be unit-tested in Node.
// The mailbox token is held in memory by the page only; it is never placed in
// a URL, storage or log.

const ESCAPES = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };

export function escapeHtml(value) {
  return String(value ?? '').replace(/[&<>"']/g, (ch) => ESCAPES[ch]);
}

export function renderMailbox(messages) {
  if (!Array.isArray(messages) || messages.length === 0) {
    return '<p class="empty">No messages in this mailbox.</p>';
  }
  const items = messages.map((message) => {
    const subject = escapeHtml(message.subject ?? '(no subject)');
    const from = escapeHtml(message.from ?? '');
    const id = escapeHtml(message.id ?? '');
    const text = escapeHtml(message.text ?? '');
    return `<article class="msg"><h3>${subject}</h3><p class="meta">${from} &middot; ${id}</p><div class="body">${text}</div></article>`;
  }).join('');
  return `<div class="messages">${items}</div>`;
}

export async function fetchMailbox(token, { base = '', fetchImpl = globalThis.fetch } = {}) {
  if (typeof token !== 'string' || token.length === 0) return { status: 0, json: null };
  const res = await fetchImpl(`${base}/v1/mailbox`, { headers: { authorization: `Bearer ${token}` } });
  let json = null;
  try { json = await res.json(); } catch { json = null; }
  return { status: res.status, json };
}

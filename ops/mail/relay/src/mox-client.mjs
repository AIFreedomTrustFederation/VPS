// Hands a validated message to Mox's webapi Send method over loopback.
// API: POST <base>/Send, form field "request" = JSON, HTTP basic auth with an
// account login address (https://pkg.go.dev/github.com/mjl-/mox/webapi).
export class MoxError extends Error {
  constructor(reason, status = 0) {
    super(reason);
    this.name = 'MoxError';
    this.reason = reason;
    this.status = status;
  }
}

export class MoxClient {
  constructor({ baseUrl, login, password, timeoutMs = 8000, fetchImpl = globalThis.fetch }) {
    const url = new URL(baseUrl);
    if (!['127.0.0.1', '[::1]', 'localhost'].includes(url.hostname)) {
      throw new Error('MOX_WEBAPI_URL must be loopback; message bodies never leave the host before Mox');
    }
    this.sendUrl = new URL('Send', baseUrl.endsWith('/') ? baseUrl : `${baseUrl}/`).toString();
    this.auth = `Basic ${Buffer.from(`${login}:${password}`).toString('base64')}`;
    this.timeoutMs = timeoutMs;
    this.fetchImpl = fetchImpl;
  }

  async send({ from, to, subject, text, relayId }) {
    const request = {
      From: [{ Name: from.name, Address: from.address }],
      To: [{ Address: to }],
      Subject: subject,
      Text: text,
      Extra: { aiftrelayid: relayId },
      Headers: [['Auto-Submitted', 'auto-generated']],
      SaveSent: false,
    };
    const body = new URLSearchParams({ request: JSON.stringify(request) }).toString();
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), this.timeoutMs);
    let res;
    try {
      res = await this.fetchImpl(this.sendUrl, {
        method: 'POST',
        headers: { authorization: this.auth, 'content-type': 'application/x-www-form-urlencoded' },
        body,
        signal: controller.signal,
      });
    } catch (err) {
      throw new MoxError(err?.name === 'AbortError' ? 'mox_timeout' : 'mox_unreachable');
    } finally {
      clearTimeout(timer);
    }
    // Never surface Mox's error text: it can contain the recipient address.
    if (res.status !== 200) throw new MoxError(res.status === 400 ? 'mox_rejected' : 'mox_error', res.status);
    let json;
    try { json = await res.json(); } catch { throw new MoxError('mox_bad_response', res.status); }
    const queueMsgId = json?.Submissions?.[0]?.QueueMsgID;
    if (!Number.isInteger(queueMsgId)) throw new MoxError('mox_bad_response', res.status);
    return { queueMsgId };
  }
}

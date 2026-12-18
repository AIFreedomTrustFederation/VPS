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

  async _postRequest(request) {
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
    return { queueMsgId, messageId: typeof json?.MessageID === 'string' ? json.MessageID : null };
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
    const { queueMsgId } = await this._postRequest(request);
    return { queueMsgId };
  }

  // Separate authenticated attachment delivery path (does not alter /v1/send link-only relay).
  async sendWithAttachments({ from, to, subject, text, attachments, relayId, headers = [] }) {
    if (!Array.isArray(attachments) || attachments.length === 0) {
      throw new MoxError('attachments_required', 400);
    }
    const attachedFiles = attachments.map((att) => {
      if (!att || typeof att.name !== 'string' || !att.name || typeof att.contentType !== 'string' || !att.contentType) {
        throw new MoxError('attachment_invalid', 400);
      }
      const dataBase64 = Buffer.isBuffer(att.data)
        ? att.data.toString('base64')
        : (typeof att.data === 'string' ? att.data : '');
      if (!dataBase64) throw new MoxError('attachment_empty', 400);
      return {
        Name: att.name,
        ContentType: att.contentType,
        Data: dataBase64,
      };
    });
    const extraHeaders = [['Auto-Submitted', 'auto-generated']];
    for (const entry of headers) {
      if (Array.isArray(entry) && entry.length === 2 && typeof entry[0] === 'string' && typeof entry[1] === 'string') {
        extraHeaders.push([entry[0], entry[1]]);
      }
    }
    const request = {
      From: [{ Name: from.name || '', Address: from.address }],
      To: [{ Address: to }],
      Subject: subject,
      Text: text,
      AttachedFiles: attachedFiles,
      Extra: relayId ? { aiftrelayid: relayId } : {},
      Headers: extraHeaders,
      SaveSent: false,
    };
    return this._postRequest(request);
  }
}

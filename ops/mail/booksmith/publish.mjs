// Booksmith publication workflow through Federation Mail.
// Verifies the publication hash/format, uploads through the authenticated
// attachment path, and optionally triggers verified MIME delivery through
// the attachment service's durable outbox or a supplied gateway hook.
// No Gmail or external email provider is used.
import { readFile } from 'node:fs/promises';
import { createHash } from 'node:crypto';
import { extname } from 'node:path';

const SUPPORTED = new Map([
  ['.pdf', 'application/pdf'],
  ['.epub', 'application/epub+zip'],
]);

export class PublicationError extends Error {
  constructor(reason, status = 422) {
    super(reason);
    this.name = 'PublicationError';
    this.reason = reason;
    this.status = status;
  }
}

export async function publishPublication({
  filePath,
  expectedSha256 = null,
  recipient,
  identity,
  idempotencyKey,
  attachmentBaseUrl,
  token,
  gatewaySend = null,
  deliver = false,
  from = null,
  subject = null,
  text = null,
  deliveryKey = null,
  retries = 2,
  fetchImpl = globalThis.fetch,
}) {
  if (!filePath || !recipient || !idempotencyKey || !attachmentBaseUrl || !token) {
    throw new PublicationError('publication_arguments_missing', 400);
  }
  const ext = extname(filePath).toLowerCase();
  const contentType = SUPPORTED.get(ext);
  if (!contentType) throw new PublicationError('publication_format_not_supported');
  const data = await readFile(filePath);
  const sha256 = createHash('sha256').update(data).digest('hex');
  if (expectedSha256 && expectedSha256.toLowerCase() !== sha256) throw new PublicationError('publication_hash_mismatch');
  if (data.length === 0) throw new PublicationError('publication_empty');

  const fileName = filePath.split(/[\\/]/).pop();
  const baseUrl = attachmentBaseUrl.replace(/\/+$/, '');
  const payload = {
    idempotencyKey,
    recipient,
    fileName,
    contentType,
    size: data.length,
    sha256,
    data: data.toString('base64'),
  };
  const headers = {
    authorization: `Bearer ${token}`,
    'content-type': 'application/json',
  };
  if (identity) headers['x-aift-identity'] = identity;

  let lastError;
  for (let attempt = 0; attempt <= retries; attempt += 1) {
    try {
      const res = await fetchImpl(`${baseUrl}/v1/attachments`, {
        method: 'POST',
        headers,
        body: JSON.stringify(payload),
      });
      const body = await res.json().catch(() => ({}));
      if (res.ok) {
        const result = {
          status: 'uploaded',
          receipt: body,
          uploadReceipt: body,
          delivery: null,
          retrieval: { status: 'unverified', retrievedAt: null, retrievedSha256: null, mailboxUid: null },
          version: null,
          sent: false,
        };
        if (deliver) {
          const deliverPayload = {
            subject: subject || `Federation publication: ${fileName} (${idempotencyKey})`,
            text: text || `Authorized Federation publication artifact ${fileName} (receipt: ${body.id}, sha256: ${sha256}).`,
            deliveryKey: deliveryKey || idempotencyKey,
          };
          if (from) deliverPayload.from = from;
          const dRes = await fetchImpl(`${baseUrl}/v1/attachments/${body.id}/deliver`, {
            method: 'POST',
            headers,
            body: JSON.stringify(deliverPayload),
          });
          const dBody = await dRes.json().catch(() => ({}));
          if (!dRes.ok && dRes.status !== 202) {
            throw new PublicationError(dBody.error || `delivery_http_${dRes.status}`, dRes.status);
          }
          result.delivery = dBody.delivery || null;
          result.retrieval = dBody.retrieval || result.retrieval;
          result.sent = result.delivery?.status === 'smtp_accepted';
          result.status = result.sent ? 'smtp_accepted' : (result.delivery?.status || 'queued');
        } else if (gatewaySend) {
          result.send = await gatewaySend({
            to: recipient,
            subject: subject || `Federation publication ${idempotencyKey}`,
            text: text || `Authorized publication artifact receipt: ${body.id}`,
            attachmentReceiptId: body.id,
          });
          result.sent = Boolean(result.send && result.send.ok !== false);
        }
        return result;
      }
      if (res.status >= 400 && res.status < 500) throw new PublicationError(body.error || 'attachment_rejected', res.status);
      lastError = new Error(`attachment_http_${res.status}`);
    } catch (err) {
      if (err instanceof PublicationError) throw err;
      lastError = err;
    }
    if (attempt < retries) {
      await new Promise((resolve) => setTimeout(resolve, Math.min(1000, 50 * 2 ** attempt)));
    }
  }
  throw new PublicationError(lastError?.reason || 'attachment_upload_failed', 502);
}

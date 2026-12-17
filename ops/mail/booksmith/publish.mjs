// Booksmith publication delivery through the authenticated attachment path.
// The artifact is hashed, verified, uploaded once with an idempotency key, and
// the receipt is returned. A caller-provided gateway hook performs the actual
// message send; this module never uses an external mail provider.
import { readFile } from 'node:fs/promises';
import { createHash } from 'node:crypto';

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
  expectedSha256,
  recipient,
  identity,
  idempotencyKey,
  attachmentBaseUrl,
  token,
  fetchImpl = globalThis.fetch,
  gatewaySend,
  retries = 2,
  now = () => Date.now(),
}) {
  if (!filePath || !recipient || !identity || !idempotencyKey || !attachmentBaseUrl || !token) {
    throw new PublicationError('publication_arguments_incomplete');
  }
  const data = await readFile(filePath);
  const dot = filePath.lastIndexOf('.');
  const ext = dot === -1 ? '' : filePath.slice(dot).toLowerCase();
  const contentType = SUPPORTED.get(ext);
  if (!contentType) throw new PublicationError('publication_format_not_supported');
  const sha256 = createHash('sha256').update(data).digest('hex');
  if (expectedSha256 && expectedSha256.toLowerCase() !== sha256) throw new PublicationError('publication_hash_mismatch');
  if (data.length === 0) throw new PublicationError('publication_empty');

  const payload = {
    idempotencyKey,
    recipient,
    fileName: filePath.split(/[\\/]/).pop(),
    contentType,
    size: data.length,
    sha256,
    data: data.toString('base64'),
  };

  let lastError;
  for (let attempt = 0; attempt <= retries; attempt += 1) {
    try {
      const res = await fetchImpl(`${attachmentBaseUrl.replace(/\/+$/, '')}/v1/attachments`, {
        method: 'POST',
        headers: {
          authorization: `Bearer ${token}`,
          'content-type': 'application/json',
          'x-aift-identity': identity,
        },
        body: JSON.stringify(payload),
      });
      const body = await res.json().catch(() => ({}));
      if (res.ok) {
        const result = { status: 'uploaded', receipt: body, version: null, sent: false };
        if (gatewaySend) {
          result.send = await gatewaySend({
            to: recipient,
            subject: `Federation publication ${idempotencyKey}`,
            text: `Authorized publication artifact receipt: ${body.id}`,
            attachmentReceiptId: body.id,
          });
          result.sent = Boolean(result.send && result.send.ok !== false);
        }
        return result;
      }
      if (res.status >= 400 && res.status < 500) throw new PublicationError(body.error || 'attachment_rejected', res.status);
      lastError = new Error(`attachment_http_${res.status}`);
    } catch (err) {
      lastError = err;
    }
    await new Promise((resolve) => setTimeout(resolve, Math.min(1000, 50 * 2 ** attempt)));
  }
  throw new PublicationError(lastError?.reason || 'attachment_upload_failed', 502);
}
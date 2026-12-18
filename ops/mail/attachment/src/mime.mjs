// Pure Node.js RFC 5322 / RFC 2045 multipart/mixed MIME builder and parser
// for Federation Mail verified attachment transport.
import { createHash, randomBytes } from 'node:crypto';

function assertSafeHeaderValue(name, value) {
  if (typeof value !== 'string' || /[\r\n\0]/.test(value)) {
    throw new Error(`invalid_header_${name}`);
  }
  return value;
}

function sanitizeParam(value) {
  return assertSafeHeaderValue('param', value).replace(/[\\"]/g, '_');
}

function wrapBase64(base64) {
  const lines = [];
  for (let i = 0; i < base64.length; i += 76) {
    lines.push(base64.slice(i, i + 76));
  }
  return lines.join('\r\n');
}

function formatAddress(addr) {
  if (typeof addr === 'string') return assertSafeHeaderValue('address', addr.trim());
  if (addr && typeof addr.address === 'string') {
    const clean = assertSafeHeaderValue('address', addr.address.trim());
    if (addr.name) {
      const name = sanitizeParam(addr.name.trim());
      return `"${name}" <${clean}>`;
    }
    return clean;
  }
  throw new Error('invalid_address');
}

export function buildMultipartMime({
  from,
  to,
  subject,
  text,
  attachments,
  messageId,
  date = new Date(),
  headers = [],
}) {
  if (!Array.isArray(attachments) || attachments.length === 0) {
    throw new Error('mime_attachments_required');
  }
  const fromHeader = formatAddress(from);
  const toHeader = formatAddress(to);
  const subjectHeader = assertSafeHeaderValue('subject', String(subject || ''));
  const domain = (typeof from === 'string' ? from : from?.address || 'mail.aifreedomtrust.com').split('@')[1] || 'mail.aifreedomtrust.com';
  const msgId = messageId
    ? assertSafeHeaderValue('message_id', messageId)
    : `<${randomBytes(16).toString('hex')}@${domain.replace(/[^A-Za-z0-9.-]/g, '')}>`;
  const boundary = `aift-mixed-${randomBytes(16).toString('hex')}`;

  const headerLines = [
    `From: ${fromHeader}`,
    `To: ${toHeader}`,
    `Subject: ${subjectHeader}`,
    `Date: ${date.toUTCString()}`,
    `Message-ID: ${msgId}`,
    'MIME-Version: 1.0',
    'Auto-Submitted: auto-generated',
  ];
  for (const [k, v] of headers) {
    headerLines.push(`${assertSafeHeaderValue('header_name', k)}: ${assertSafeHeaderValue(k, v)}`);
  }
  headerLines.push(`Content-Type: multipart/mixed; boundary="${boundary}"`);

  const normalizedText = String(text || '').replace(/\r?\n/g, '\r\n');
  const parts = [
    [
      `--${boundary}`,
      'Content-Type: text/plain; charset=utf-8',
      'Content-Transfer-Encoding: 8bit',
      '',
      normalizedText,
    ].join('\r\n'),
  ];

  for (const att of attachments) {
    const fileName = sanitizeParam(att.fileName || att.name);
    const contentType = assertSafeHeaderValue('content_type', att.contentType);
    const bytes = Buffer.isBuffer(att.data) ? att.data : Buffer.from(att.data, 'base64');
    const b64 = wrapBase64(bytes.toString('base64'));
    parts.push([
      `--${boundary}`,
      `Content-Type: ${contentType}; name="${fileName}"`,
      `Content-Disposition: attachment; filename="${fileName}"`,
      'Content-Transfer-Encoding: base64',
      '',
      b64,
    ].join('\r\n'));
  }

  parts.push(`--${boundary}--`, '');
  const raw = Buffer.from(`${headerLines.join('\r\n')}\r\n\r\n${parts.join('\r\n')}`, 'utf8');
  return { raw, messageId: msgId, boundary };
}

function parseHeaders(headerBlock) {
  const unfolded = headerBlock.replace(/\r?\n[ \t]+/g, ' ');
  const headers = new Map();
  for (const line of unfolded.split(/\r?\n/)) {
    if (!line.trim()) continue;
    const idx = line.indexOf(':');
    if (idx <= 0) continue;
    const key = line.slice(0, idx).trim().toLowerCase();
    const val = line.slice(idx + 1).trim();
    if (headers.has(key)) {
      const prev = headers.get(key);
      headers.set(key, Array.isArray(prev) ? [...prev, val] : [prev, val]);
    } else {
      headers.set(key, val);
    }
  }
  return headers;
}

function extractParam(headerValue, paramName) {
  if (!headerValue) return null;
  const val = Array.isArray(headerValue) ? headerValue[0] : String(headerValue);
  const quoted = new RegExp(`${paramName}=(?:"([^"]+)"|([^;\\s]+))`, 'i').exec(val);
  return quoted ? (quoted[1] ?? quoted[2]) : null;
}

export function parseMultipartMime(rawInput) {
  const raw = Buffer.isBuffer(rawInput) ? rawInput.toString('latin1') : String(rawInput);
  const sepIdx = raw.indexOf('\r\n\r\n');
  const sepLen = sepIdx >= 0 ? 4 : 2;
  const splitAt = sepIdx >= 0 ? sepIdx : raw.indexOf('\n\n');
  if (splitAt < 0) throw new Error('mime_headers_missing');

  const topHeaders = parseHeaders(raw.slice(0, splitAt));
  const body = raw.slice(splitAt + sepLen);
  const topContentType = String(topHeaders.get('content-type') || '');
  const boundary = extractParam(topContentType, 'boundary');

  const attachments = [];
  let text = '';

  function walkParts(partBody, partBoundary) {
    const delimiter = `--${partBoundary}`;
    const segments = partBody.split(delimiter);
    for (let i = 1; i < segments.length; i += 1) {
      let seg = segments[i];
      if (seg.startsWith('--')) break;
      seg = seg.replace(/^\r?\n/, '').replace(/\r?\n$/, '');
      const pSep = seg.indexOf('\r\n\r\n');
      const pLen = pSep >= 0 ? 4 : 2;
      const pSplit = pSep >= 0 ? pSep : seg.indexOf('\n\n');
      if (pSplit < 0) continue;
      const pHeaders = parseHeaders(seg.slice(0, pSplit));
      const pContent = seg.slice(pSplit + pLen);
      const pType = String(pHeaders.get('content-type') || 'text/plain').split(';')[0].trim().toLowerCase();
      const nestedBoundary = extractParam(pHeaders.get('content-type'), 'boundary');
      if (pType.startsWith('multipart/') && nestedBoundary) {
        walkParts(pContent, nestedBoundary);
        continue;
      }
      const disposition = String(pHeaders.get('content-disposition') || '').toLowerCase();
      const encoding = String(pHeaders.get('content-transfer-encoding') || '7bit').trim().toLowerCase();
      const fileName = extractParam(pHeaders.get('content-disposition'), 'filename')
        || extractParam(pHeaders.get('content-type'), 'name');

      if (disposition.startsWith('attachment') || (fileName && pType !== 'text/plain')) {
        const cleaned = pContent.replace(/[\r\n\s]+/g, '');
        const bytes = encoding === 'base64' ? Buffer.from(cleaned, 'base64') : Buffer.from(pContent, 'latin1');
        attachments.push({
          fileName: fileName || 'attachment.bin',
          contentType: pType,
          size: bytes.length,
          sha256: createHash('sha256').update(bytes).digest('hex'),
          data: bytes,
        });
      } else if (pType === 'text/plain' && !text) {
        text = encoding === 'base64'
          ? Buffer.from(pContent.replace(/[\r\n\s]+/g, ''), 'base64').toString('utf8')
          : Buffer.from(pContent, 'latin1').toString('utf8');
      }
    }
  }

  if (boundary) {
    walkParts(body, boundary);
  } else {
    text = Buffer.from(body, 'latin1').toString('utf8');
  }

  return {
    headers: Object.fromEntries(topHeaders),
    messageId: topHeaders.get('message-id') || null,
    subject: topHeaders.get('subject') || null,
    from: topHeaders.get('from') || null,
    to: topHeaders.get('to') || null,
    contentType: topContentType,
    text,
    attachments,
  };
}

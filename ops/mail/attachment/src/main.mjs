#!/usr/bin/env node
// Attachment submission service entry point.
import { createAttachmentServer } from './server.mjs';

const dataDir = process.env.ATTACHMENT_DATA_DIR || '/var/lib/aift-attachment';
const tokenFile = process.env.ATTACHMENT_TOKEN_FILE;
const port = Number(process.env.ATTACHMENT_PORT || 8788);
const host = process.env.ATTACHMENT_HOST || '127.0.0.1';
const allowed = process.env.ATTACHMENT_ALLOWED_RECIPIENTS
  ? new Set(process.env.ATTACHMENT_ALLOWED_RECIPIENTS.split(',').map((value) => value.trim().toLowerCase()).filter(Boolean))
  : null;

if (!tokenFile) {
  console.error('ATTACHMENT_TOKEN_FILE is required');
  process.exit(2);
}

const limits = {
  maxAttachmentBytes: Number(process.env.ATTACHMENT_MAX_BYTES || 20 * 1024 * 1024),
  maxTextBytes: Number(process.env.ATTACHMENT_MAX_TEXT_BYTES || 2 * 1024 * 1024),
  maxTotalBytesPerIdentity: Number(process.env.ATTACHMENT_MAX_TOTAL_BYTES || 512 * 1024 * 1024),
  maxCountPerIdentity: Number(process.env.ATTACHMENT_MAX_COUNT || 500),
  maxRatePerIdentity: Number(process.env.ATTACHMENT_MAX_RATE || 10),
  maxArchiveEntries: Number(process.env.ATTACHMENT_MAX_ARCHIVE_ENTRIES || 1000),
  maxArchiveUncompressedBytes: Number(process.env.ATTACHMENT_MAX_ARCHIVE_UNCOMPRESSED || 200 * 1024 * 1024),
  maxArchiveRatio: Number(process.env.ATTACHMENT_MAX_ARCHIVE_RATIO || 200),
  maxGzipInflatedBytes: Number(process.env.ATTACHMENT_MAX_GZIP_INFLATED || 64 * 1024 * 1024),
  maxFileNameLength: 180,
  maxIdempotencyKeyLength: 128,
};

const { server } = await createAttachmentServer({
  dataDir,
  tokenFile,
  limits,
  allowedRecipients: allowed,
  allowUnscanned: process.env.ATTACHMENT_ALLOW_UNSCANNED === '1',
  scanCommand: process.env.ATTACHMENT_SCAN_CMD || '',
});

server.listen(port, host, () => {
  console.log(`aift-mail-attachment listening on ${host}:${port} data=${dataDir}`);
});

for (const signal of ['SIGTERM', 'SIGINT']) {
  process.on(signal, () => server.close(() => process.exit(0)));
}
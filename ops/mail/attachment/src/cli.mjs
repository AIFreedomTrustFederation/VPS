#!/usr/bin/env node
// Operator/application CLI for the attachment submission path.
import { readFile } from 'node:fs/promises';
import { createHash } from 'node:crypto';

const MIME_BY_EXT = new Map([
  ['.pdf', 'application/pdf'],
  ['.epub', 'application/epub+zip'],
  ['.md', 'text/markdown'],
  ['.markdown', 'text/markdown'],
  ['.txt', 'text/plain'],
  ['.doc', 'application/msword'],
  ['.xls', 'application/vnd.ms-excel'],
  ['.ppt', 'application/vnd.ms-powerpoint'],
  ['.docx', 'application/vnd.openxmlformats-officedocument.wordprocessingml.document'],
  ['.xlsx', 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'],
  ['.pptx', 'application/vnd.openxmlformats-officedocument.presentationml.presentation'],
  ['.zip', 'application/zip'],
  ['.tar', 'application/x-tar'],
  ['.gz', 'application/gzip'],
  ['.tgz', 'application/x-gzip'],
]);

function usage() {
  console.error('usage: attachment submit --file <path> --recipient <email> --identity <id> --key <idempotency-key> [--base-url URL] [--token-file PATH]');
  console.error('       attachment health --base-url URL [--token-file PATH]');
  console.error('       attachment receipt --id <sha256> --base-url URL [--token-file PATH]');
}

function arg(name, fallback) {
  const index = process.argv.indexOf(name);
  return index >= 0 ? process.argv[index + 1] : fallback;
}

const [command, ...rest] = process.argv.slice(2);
if (!command || ['-h', '--help', 'help'].includes(command)) {
  usage();
  process.exit(command ? 0 : 2);
}

const baseUrl = (arg('--base-url', process.env.ATTACHMENT_BASE_URL || 'http://127.0.0.1:8788')).replace(/\/+$/, '');
const tokenFile = arg('--token-file', process.env.ATTACHMENT_TOKEN_FILE);
if (!tokenFile) {
  console.error('missing --token-file or ATTACHMENT_TOKEN_FILE');
  process.exit(2);
}
const token = (await readFile(tokenFile, 'utf8')).trim();

async function post(path, body) {
  const res = await fetch(`${baseUrl}${path}`, {
    method: 'POST',
    headers: { authorization: `Bearer ${token}`, 'content-type': 'application/json', 'x-aift-identity': body.identity },
    body: JSON.stringify(body),
  });
  const text = await res.text();
  let parsed;
  try { parsed = JSON.parse(text); } catch { parsed = { error: text }; }
  if (!res.ok) {
    const error = new Error(parsed.error || `HTTP ${res.status}`);
    error.status = res.status;
    error.body = parsed;
    throw error;
  }
  return parsed;
}

if (command === 'submit') {
  const file = arg('--file');
  const recipient = arg('--recipient');
  const identity = arg('--identity');
  const key = arg('--key');
  if (!file || !recipient || !identity || !key) {
    console.error('submit requires --file, --recipient, --identity and --key');
    process.exit(2);
  }
  const data = await readFile(file);
  const dot = file.lastIndexOf('.');
  const ext = dot === -1 ? '' : file.slice(dot).toLowerCase();
  const contentType = MIME_BY_EXT.get(ext);
  if (!contentType) {
    console.error(`unsupported extension: ${ext || '(none)'}`);
    process.exit(2);
  }
  const receipt = await post('/v1/attachments', {
    idempotencyKey: key,
    recipient,
    fileName: file.split(/[\\/]/).pop(),
    contentType,
    size: data.length,
    sha256: createHash('sha256').update(data).digest('hex'),
    data: data.toString('base64'),
  });
  console.log(JSON.stringify(receipt, null, 2));
} else if (command === 'health') {
  const res = await fetch(`${baseUrl}/healthz`);
  console.log(JSON.stringify(await res.json(), null, 2));
  process.exit(res.ok ? 0 : 1);
} else if (command === 'receipt') {
  const id = arg('--id');
  if (!id) {
    console.error('receipt requires --id');
    process.exit(2);
  }
  const res = await fetch(`${baseUrl}/v1/attachments/${id}`, { headers: { authorization: `Bearer ${token}` } });
  const body = await res.json();
  console.log(JSON.stringify(body, null, 2));
  process.exit(res.ok ? 0 : 1);
} else {
  usage();
  process.exit(2);
}
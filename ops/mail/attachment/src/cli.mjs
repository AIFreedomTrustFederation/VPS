#!/usr/bin/env node
// Operator/application CLI for the authenticated attachment submission and delivery path.
import { readFile } from 'node:fs/promises';
import { createHash } from 'node:crypto';
import { fileURLToPath } from 'node:url';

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
  console.error('usage: attachment submit --file <path> --recipient <email> --key <idempotency-key> [--identity <principal>] [--base-url URL] [--token-file PATH]');
  console.error('       attachment deliver --id <receipt-id> [--from <email>] [--subject <text>] [--text <text>] [--identity <principal>] [--base-url URL] [--token-file PATH]');
  console.error('       attachment health --base-url URL');
  console.error('       attachment receipt --id <receipt-id> [--identity <principal>] [--base-url URL] [--token-file PATH]');
}

export async function runCli(argv = process.argv.slice(2), env = process.env) {
  function arg(name, fallback) {
    const index = argv.indexOf(name);
    return index >= 0 ? argv[index + 1] : fallback;
  }

  const [command] = argv;
  if (!command || ['-h', '--help', 'help'].includes(command)) {
    usage();
    return command ? 0 : 2;
  }

  const baseUrl = (arg('--base-url', env.ATTACHMENT_BASE_URL || 'http://127.0.0.1:8788')).replace(/\/+$/, '');
  if (command === 'health') {
    const res = await fetch(`${baseUrl}/healthz`);
    console.log(JSON.stringify(await res.json(), null, 2));
    return res.ok ? 0 : 1;
  }

  const tokenFile = arg('--token-file', env.ATTACHMENT_TOKEN_FILE);
  if (!tokenFile) {
    console.error('missing --token-file or ATTACHMENT_TOKEN_FILE');
    return 2;
  }
  const token = (await readFile(tokenFile, 'utf8')).trim();
  const identity = arg('--identity', env.ATTACHMENT_PRINCIPAL || '');

  function authHeaders(extra = {}) {
    const headers = { authorization: `Bearer ${token}`, ...extra };
    if (identity) headers['x-aift-identity'] = identity;
    return headers;
  }

  async function post(path, body) {
    const res = await fetch(`${baseUrl}${path}`, {
      method: 'POST',
      headers: authHeaders({ 'content-type': 'application/json' }),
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
    const key = arg('--key');
    if (!file || !recipient || !key) {
      console.error('submit requires --file, --recipient and --key');
      return 2;
    }
    const data = await readFile(file);
    const dot = file.lastIndexOf('.');
    const ext = dot === -1 ? '' : file.slice(dot).toLowerCase();
    const contentType = MIME_BY_EXT.get(ext);
    if (!contentType) {
      console.error(`unsupported extension: ${ext || '(none)'}`);
      return 2;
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
    return 0;
  }

  if (command === 'deliver') {
    const id = arg('--id');
    if (!id) {
      console.error('deliver requires --id');
      return 2;
    }
    const payload = {};
    const from = arg('--from');
    const subject = arg('--subject');
    const text = arg('--text');
    const deliveryKey = arg('--delivery-key');
    if (from) payload.from = from;
    if (subject) payload.subject = subject;
    if (text) payload.text = text;
    if (deliveryKey) payload.deliveryKey = deliveryKey;
    const result = await post(`/v1/attachments/${id}/deliver`, payload);
    console.log(JSON.stringify(result, null, 2));
    return 0;
  }

  if (command === 'receipt') {
    const id = arg('--id');
    if (!id) {
      console.error('receipt requires --id');
      return 2;
    }
    const res = await fetch(`${baseUrl}/v1/attachments/${id}`, { headers: authHeaders() });
    const body = await res.json();
    console.log(JSON.stringify(body, null, 2));
    return res.ok ? 0 : 1;
  }

  usage();
  return 2;
}

if (process.argv[1] && fileURLToPath(import.meta.url) === process.argv[1]) {
  runCli().then((code) => process.exit(code)).catch((err) => {
    console.error(JSON.stringify({ error: err.message, status: err.status || 1, body: err.body || null }));
    process.exit(1);
  });
}

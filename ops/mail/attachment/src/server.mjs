// Separate, authenticated attachment submission path.
// Stores content-addressed blobs, enforces quotas/rate limits/idempotency,
// scans when a scanner is configured, and appends a hash-chained audit log.
// No outbound network requests and no user-supplied URLs.
import { createServer } from 'node:http';
import { createHash, randomBytes } from 'node:crypto';
import {
  appendFile, chmod, mkdir, open, readFile, rename, rm, stat, writeFile,
} from 'node:fs/promises';
import { join } from 'node:path';
import { spawn } from 'node:child_process';
import {
  AttachmentError, DEFAULT_LIMITS, detectAndValidate, normalizeMime,
} from './validate.mjs';

const GENESIS = '0'.repeat(64);

function sha256(data) {
  return createHash('sha256').update(data).digest('hex');
}

function canonical(value) {
  return JSON.stringify(value);
}

async function pathExists(path) {
  try { await stat(path); return true; } catch { return false; }
}

async function appendJson(file, value) {
  const line = `${canonical(value)}\n`;
  const handle = await open(file, 'a');
  try {
    await handle.writeFile(line, 'utf8');
    await handle.datasync();
  } finally {
    await handle.close();
  }
}

async function readJsonl(file) {
  let text;
  try { text = await readFile(file, 'utf8'); }
  catch (err) { if (err.code === 'ENOENT') return []; throw err; }
  const rows = [];
  for (const line of text.split('\n')) {
    if (!line.trim()) continue;
    try { rows.push(JSON.parse(line)); } catch { throw new Error(`corrupt audit line in ${file}`); }
  }
  return rows;
}

function normalizeRecipient(value) {
  if (typeof value !== 'string') throw new AttachmentError('recipient_invalid');
  const email = value.trim().toLowerCase();
  if (!/^[^\s@]+@[^\s@]+\.[^\s@]{2,}$/.test(email) || email.length > 254) {
    throw new AttachmentError('recipient_invalid');
  }
  return email;
}

function normalizeIdentity(value) {
  if (typeof value !== 'string' || !/^[A-Za-z0-9._:@-]{1,254}$/.test(value)) {
    throw new AttachmentError('identity_invalid');
  }
  return value;
}

function safeEqual(a, b) {
  const ha = sha256(String(a));
  const hb = sha256(String(b));
  return ha === hb;
}

export async function createAttachmentServer({
  dataDir,
  tokenFile,
  limits = DEFAULT_LIMITS,
  allowedRecipients = null,
  allowUnscanned = process.env.ATTACHMENT_ALLOW_UNSCANNED === '1',
  scanCommand = process.env.ATTACHMENT_SCAN_CMD || '',
  scanTimeoutMs = 30000,
  now = () => Date.now(),
} = {}) {
  if (!dataDir || !tokenFile) throw new Error('dataDir and tokenFile are required');
  const blobsDir = join(dataDir, 'blobs');
  const quarantineDir = join(dataDir, 'quarantine');
  const auditPath = join(dataDir, 'audit.jsonl');
  const idemPath = join(dataDir, 'idempotency.jsonl');
  const token = (await readFile(tokenFile, 'utf8')).trim();
  if (token.length < 24) throw new Error('attachment token must be at least 24 characters');

  await mkdir(blobsDir, { recursive: true, mode: 0o700 });
  await mkdir(quarantineDir, { recursive: true, mode: 0o700 });

  let lastHash = GENESIS;
  const quota = new Map();
  const idempotency = new Map();

  // Load and verify the audit chain and quotas before serving.
  const auditRows = await readJsonl(auditPath);
  for (const row of auditRows) {
    if (row.decision !== 'accepted' && row.decision !== 'denied') throw new Error('unknown audit decision');
    const { hash, ...body } = row;
    if (sha256(`${row.prev}\n${canonical(body)}`) !== hash) throw new Error('audit chain mismatch');
    lastHash = hash;
    if (row.decision === 'accepted') {
      const current = quota.get(row.identity) || { count: 0, bytes: 0 };
      current.count += 1;
      current.bytes += row.size;
      quota.set(row.identity, current);
    }
  }
  const idemRows = await readJsonl(idemPath);
  for (const row of idemRows) idempotency.set(row.key, row);

  const rateBuckets = new Map();

  function rateLimited(identity) {
    const nowMs = now();
    const recent = (rateBuckets.get(identity) || []).filter((ts) => nowMs - ts < 60_000);
    if (recent.length >= limits.maxRatePerIdentity) {
      rateBuckets.set(identity, recent);
      return true;
    }
    recent.push(nowMs);
    rateBuckets.set(identity, recent);
    return false;
  }

  async function runScan(file) {
    if (!scanCommand) {
      if (!allowUnscanned) throw new AttachmentError('malware_scanner_unconfigured');
      return 'unscanned_test';
    }
    const command = scanCommand.includes('{file}') ? scanCommand.replaceAll('{file}', file) : `${scanCommand} "${file}"`;
    const result = await new Promise((resolve) => {
      const child = spawn(command, { shell: true, stdio: ['ignore', 'pipe', 'pipe'] });
      let stdout = '';
      let stderr = '';
      const timer = setTimeout(() => child.kill('SIGKILL'), scanTimeoutMs);
      child.stdout.on('data', (chunk) => { stdout += chunk; });
      child.stderr.on('data', (chunk) => { stderr += chunk; });
      child.on('error', (err) => { clearTimeout(timer); resolve({ ok: false, reason: `scan_error:${err.code}` }); });
      child.on('close', (code) => {
        clearTimeout(timer);
        resolve({ ok: code === 0, reason: code === 0 ? 'clean' : `scan_exit_${code}`, stdout, stderr });
      });
    });
    if (!result.ok) throw new AttachmentError(result.reason || 'malware_scan_failed');
    return result.reason || 'clean';
  }

  async function writeBlob(data, digest) {
    const finalPath = join(blobsDir, digest);
    if (await pathExists(finalPath)) {
      const existing = await readFile(finalPath);
      if (sha256(existing) !== digest) throw new Error('blob_hash_mismatch');
      return finalPath;
    }
    const temp = join(blobsDir, `.tmp-${randomBytes(8).toString('hex')}`);
    await writeFile(temp, data, { mode: 0o600 });
    await rename(temp, finalPath);
    await chmod(finalPath, 0o600);
    return finalPath;
  }

  let auditRowsLength = auditRows.length;

  async function appendAudit(record) {
    const body = { ...record, seq: auditRowsLength + 1, prev: lastHash, ts: new Date(now()).toISOString() };
    const hash = sha256(`${lastHash}\n${canonical(body)}`);
    const row = { ...body, hash };
    await appendJson(auditPath, row);
    lastHash = hash;
    auditRowsLength += 1;
    return row;
  }

  async function handleSubmit(req, res) {
    const raw = await readJson(req, limits.maxAttachmentBytes + 64 * 1024);
    let payload;
    try { payload = JSON.parse(raw.toString('utf8')); }
    catch { return json(res, 400, { error: 'body_not_json' }); }
    if (!payload || typeof payload !== 'object' || Array.isArray(payload)) {
      return json(res, 400, { error: 'body_not_object' });
    }

    const identity = normalizeIdentity(req.headers['x-aift-identity']);
    const key = payload.idempotencyKey;
    if (typeof key !== 'string' || !/^[A-Za-z0-9._:-]{8,128}$/.test(key)) {
      return json(res, 400, { error: 'idempotency_key_invalid' });
    }
    const recipient = normalizeRecipient(payload.recipient);
    if (allowedRecipients && !allowedRecipients.has(recipient)) {
      await appendAudit({ decision: 'denied', identity, recipient, reason: 'recipient_not_authorized' });
      return json(res, 403, { error: 'recipient_not_authorized' });
    }
    if (rateLimited(identity)) return json(res, 429, { error: 'rate_limited' });

    const forbidden = ['url', 'source', 'fetch', 'href', 'uri'];
    for (const field of forbidden) {
      if (field in payload) return json(res, 422, { error: 'ssrf_forbidden' });
    }
    if (!payload || typeof payload !== 'object' || Array.isArray(payload)) {
      return json(res, 400, { error: 'body_not_object' });
    }
    const allowedFields = new Set(['idempotencyKey', 'recipient', 'fileName', 'contentType', 'size', 'sha256', 'data']);
    for (const field of Object.keys(payload)) {
      if (!allowedFields.has(field)) return json(res, 400, { error: 'unexpected_field' });
    }
    if (typeof payload.data !== 'string' || !/^[A-Za-z0-9+/]*={0,2}$/.test(payload.data) || payload.data.length % 4 !== 0) {
      return json(res, 400, { error: 'data_not_base64' });
    }
    const data = Buffer.from(payload.data, 'base64');
    if (data.length !== payload.size) return json(res, 400, { error: 'size_mismatch' });

    const payloadHash = sha256(canonical({
      key, recipient, fileName: payload.fileName, contentType: payload.contentType,
      size: payload.size, sha256: payload.sha256, data: payload.data,
    }));
    const prior = idempotency.get(key);
    if (prior) {
      if (prior.payloadHash !== payloadHash) return json(res, 409, { error: 'idempotency_conflict' });
      return json(res, 200, { ...prior.receipt, replayed: true });
    }

    let validated;
    try {
      validated = detectAndValidate(data, {
        contentType: payload.contentType,
        fileName: payload.fileName,
        size: payload.size,
        sha256: payload.sha256,
        limits,
      });
    } catch (err) {
      if (!(err instanceof AttachmentError)) throw err;
      await appendAudit({ decision: 'denied', identity, recipient, reason: err.reason, size: data.length });
      return json(res, err.status || 422, { error: err.reason });
    }

    const current = quota.get(identity) || { count: 0, bytes: 0 };
    if (current.count >= limits.maxCountPerIdentity || current.bytes + data.length > limits.maxTotalBytesPerIdentity) {
      await appendAudit({ decision: 'denied', identity, recipient, reason: 'quota_exceeded', size: data.length });
      return json(res, 429, { error: 'quota_exceeded' });
    }

    const temp = join(quarantineDir, randomBytes(12).toString('hex'));
    await writeFile(temp, data, { mode: 0o600 });
    let scan = 'clean';
    try {
      scan = await runScan(temp);
    } catch (err) {
      await rm(temp, { force: true });
      if (!(err instanceof AttachmentError)) throw err;
      await appendAudit({ decision: 'denied', identity, recipient, reason: err.reason, size: data.length });
      return json(res, err.status || 422, { error: err.reason });
    }

    const receiptId = sha256(`${identity}|${recipient}|${key}|${validated.sha256}|${validated.size}`);
    const receipt = {
      id: receiptId,
      status: 'accepted',
      sha256: validated.sha256,
      size: validated.size,
      fileName: validated.fileName,
      contentType: validated.contentType,
      recipient,
      identity,
      scan,
      createdAt: new Date(now()).toISOString(),
    };
    await writeBlob(data, validated.sha256);
    await rm(temp, { force: true });
    const idemRow = { key, payloadHash, receipt };
    await appendJson(idemPath, idemRow);
    idempotency.set(key, idemRow);
    const audit = await appendAudit({
      decision: 'accepted',
      identity,
      recipient,
      fileName: validated.fileName,
      contentType: validated.contentType,
      size: validated.size,
      sha256: validated.sha256,
      scan,
      receiptId,
    });
    const currentQuota = quota.get(identity) || { count: 0, bytes: 0 };
    currentQuota.count += 1;
    currentQuota.bytes += validated.size;
    quota.set(identity, currentQuota);
    return json(res, 201, { ...receipt, auditSeq: audit.seq, auditHash: audit.hash });
  }

  async function handleReceipt(req, res, id) {
    if (!/^[0-9a-f]{64}$/.test(id)) return json(res, 404, { error: 'not_found' });
    for (const row of idempotency.values()) {
      if (row.receipt.id === id) return json(res, 200, row.receipt);
    }
    return json(res, 404, { error: 'not_found' });
  }

  const server = createServer(async (req, res) => {
    try {
      const url = new URL(req.url || '/', 'http://localhost');
      if (req.method === 'GET' && url.pathname === '/healthz') {
        return json(res, 200, {
          status: 'ok',
          counts: Object.fromEntries(quota),
          limits: {
            maxAttachmentBytes: limits.maxAttachmentBytes,
            maxTotalBytesPerIdentity: limits.maxTotalBytesPerIdentity,
            maxRatePerIdentity: limits.maxRatePerIdentity,
          },
        });
      }
      if (req.method === 'GET' && url.pathname.startsWith('/v1/attachments/')) {
        const auth = String(req.headers.authorization || '');
        if (!safeEqual(auth, `Bearer ${token}`)) return json(res, 401, { error: 'bearer_invalid' });
        return handleReceipt(req, res, url.pathname.slice('/v1/attachments/'.length));
      }
      if (req.method === 'POST' && url.pathname === '/v1/attachments') {
        const auth = String(req.headers.authorization || '');
        if (!safeEqual(auth, `Bearer ${token}`)) return json(res, 401, { error: 'bearer_invalid' });
        return await handleSubmit(req, res);
      }
      return json(res, 404, { error: 'not_found' });
    } catch (err) {
      if (err instanceof AttachmentError) return json(res, err.status || 422, { error: err.reason });
      return json(res, 500, { error: 'internal_error' });
    }
  });

  async function readJson(req, limit) {
    const declared = Number(req.headers['content-length']);
    if (Number.isFinite(declared) && declared > limit) {
      req.resume();
      throw new AttachmentError('body_too_large', 413);
    }
    const chunks = [];
    let size = 0;
    for await (const chunk of req) {
      size += chunk.length;
      if (size > limit) throw new AttachmentError('body_too_large', 413);
      chunks.push(chunk);
    }
    return Buffer.concat(chunks);
  }

  function json(res, status, body) {
    const payload = canonical(body);
    res.writeHead(status, { 'content-type': 'application/json', 'cache-control': 'no-store', 'content-length': Buffer.byteLength(payload) });
    res.end(payload);
  }

  return {
    server,
    dirs: { blobs: blobsDir, quarantine: quarantineDir, audit: auditPath, idempotency: idemPath },
    limits,
  };
}
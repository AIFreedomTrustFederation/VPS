// Separate, authenticated attachment submission and verified MIME delivery path.
// Stores content-addressed blobs, binds credentials to FIAM principals, enforces
// atomic quotas/rate limits/idempotency, scans fail-closed, maintains a hash-chained
// anchored audit log, and drives durable MIME outbox delivery with retry reconciliation.
// No outbound network requests to user-supplied URLs.
import { createServer } from 'node:http';
import { createHash, randomBytes, timingSafeEqual } from 'node:crypto';
import {
  chmod, mkdir, open, readdir, readFile, rename, rm, stat, writeFile,
} from 'node:fs/promises';
import { join } from 'node:path';
import { spawn } from 'node:child_process';
import {
  AttachmentError, DEFAULT_LIMITS, detectAndValidate,
} from './validate.mjs';
import { TransportError } from './transport.mjs';

export const GENESIS = '0'.repeat(64);
const VALID_AUDIT_DECISIONS = new Set([
  'accepted',
  'denied',
  'delivery_queued',
  'delivery_accepted',
  'delivery_retry_scheduled',
  'delivery_failed',
  'delivery_retrieved',
]);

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
  const handle = await open(file, 'a', 0o600);
  try {
    await handle.writeFile(line, 'utf8');
    await handle.datasync();
  } finally {
    await handle.close();
  }
}

async function writeAtomicJson(file, value) {
  const temp = `${file}.tmp-${randomBytes(8).toString('hex')}`;
  const handle = await open(temp, 'w', 0o600);
  try {
    await handle.writeFile(`${canonical(value)}\n`, 'utf8');
    await handle.datasync();
  } finally {
    await handle.close();
  }
  await rename(temp, file);
  await chmod(file, 0o600);
}

async function readJsonl(file) {
  let text;
  try { text = await readFile(file, 'utf8'); }
  catch (err) { if (err.code === 'ENOENT') return []; throw err; }
  const rows = [];
  for (const line of text.split('\n')) {
    if (!line.trim()) continue;
    try { rows.push(JSON.parse(line)); } catch { throw new Error(`corrupt jsonl line in ${file}`); }
  }
  return rows;
}

async function readJsonIfExists(file) {
  try { return JSON.parse(await readFile(file, 'utf8')); }
  catch (err) { if (err.code === 'ENOENT') return null; throw err; }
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

function safeTokenEqual(a, b) {
  const sa = String(a);
  const sb = String(b);
  const da = createHash('sha256').update(sa).digest();
  const db = createHash('sha256').update(sb).digest();
  return timingSafeEqual(da, db) && sa.length === sb.length;
}

function toRecipientSet(input) {
  if (!input) return null;
  const set = new Set();
  for (const item of input) set.add(normalizeRecipient(item));
  return set;
}

function scopedIdemKey(principal, key) {
  return `${principal}\u0000${key}`;
}

// Verifies full audit-chain continuity: genesis, monotonic seq, prev->hash linkage,
// valid decisions, and optional trusted anchor (rejecting truncation or fork).
export function verifyAuditChain(rows, { anchor = null } = {}) {
  let expectedPrev = GENESIS;
  for (let i = 0; i < rows.length; i += 1) {
    const row = rows[i];
    if (!row || typeof row !== 'object') throw new Error('audit_row_invalid');
    if (!VALID_AUDIT_DECISIONS.has(row.decision)) throw new Error('unknown_audit_decision');
    if (row.seq !== i + 1) throw new Error('audit_sequence_mismatch');
    if (row.prev !== expectedPrev) throw new Error('audit_prev_mismatch');
    const { hash, ...body } = row;
    if (typeof hash !== 'string' || sha256(`${row.prev}\n${canonical(body)}`) !== hash) {
      throw new Error('audit_chain_mismatch');
    }
    expectedPrev = hash;
  }
  if (anchor) {
    if (!Number.isInteger(anchor.seq) || anchor.seq < 0 || typeof anchor.hash !== 'string') {
      throw new Error('audit_anchor_invalid');
    }
    if (anchor.seq > rows.length) {
      throw new Error('audit_chain_truncated');
    }
    const observedHash = anchor.seq === 0 ? GENESIS : rows[anchor.seq - 1].hash;
    if (observedHash !== anchor.hash) {
      throw new Error('audit_anchor_mismatch');
    }
  }
  return { seq: rows.length, hash: expectedPrev };
}

async function loadCredentials({ credentials, credentialsFile, tokenFile, principal }) {
  const loaded = [];
  if (credentialsFile) {
    const parsed = JSON.parse(await readFile(credentialsFile, 'utf8'));
    const list = Array.isArray(parsed) ? parsed : parsed?.credentials;
    if (!Array.isArray(list) || list.length === 0) throw new Error('credentials_file_empty');
    for (const item of list) loaded.push(item);
  }
  if (Array.isArray(credentials)) {
    for (const item of credentials) loaded.push(item);
  }
  if (tokenFile) {
    if (!principal) throw new Error('principal_binding_required');
    const token = (await readFile(tokenFile, 'utf8')).trim();
    loaded.push({ token, principal });
  }
  if (loaded.length === 0) throw new Error('credentials_required');

  const normalized = [];
  for (const item of loaded) {
    if (!item || typeof item.token !== 'string' || item.token.trim().length < 24) {
      throw new Error('attachment token must be at least 24 characters');
    }
    const boundPrincipal = normalizeIdentity(item.principal);
    normalized.push({
      token: item.token.trim(),
      principal: boundPrincipal,
      allowedRecipients: toRecipientSet(item.allowedRecipients),
    });
  }
  return normalized;
}

export async function createAttachmentServer({
  dataDir,
  tokenFile = null,
  principal = null,
  credentials = null,
  credentialsFile = null,
  limits = DEFAULT_LIMITS,
  allowedRecipients = null,
  allowUnscanned = process.env.ATTACHMENT_ALLOW_UNSCANNED === '1',
  production = process.env.NODE_ENV === 'production',
  scanCommand = process.env.ATTACHMENT_SCAN_CMD || '',
  scanTimeoutMs = 30000,
  trustedAnchor = null,
  transport = null,
  defaultFrom = process.env.AIFT_MAIL_FROM || 'no-reply@mail.aifreedomtrust.com',
  retryBaseDelayMs = 200,
  defaultMaxDeliveryAttempts = 3,
  now = () => Date.now(),
} = {}) {
  if (!dataDir) throw new Error('dataDir is required');
  if (allowUnscanned && production) {
    throw new Error('malware_scanner_required_in_production');
  }
  const boundCredentials = await loadCredentials({ credentials, credentialsFile, tokenFile, principal });
  const serverAllowedRecipients = toRecipientSet(allowedRecipients);

  const blobsDir = join(dataDir, 'blobs');
  const quarantineDir = join(dataDir, 'quarantine');
  const auditPath = join(dataDir, 'audit.jsonl');
  const anchorPath = join(dataDir, 'audit.anchor.json');
  const idemPath = join(dataDir, 'idempotency.jsonl');
  const deliveriesPath = join(dataDir, 'deliveries.jsonl');

  await mkdir(blobsDir, { recursive: true, mode: 0o700 });
  await mkdir(quarantineDir, { recursive: true, mode: 0o700 });

  // Clean up orphaned quarantine files from any prior crash.
  for (const name of await readdir(quarantineDir)) {
    await rm(join(quarantineDir, name), { force: true });
  }

  // Load and verify the audit chain against both durable anchor and external trustedAnchor.
  const auditRows = await readJsonl(auditPath);
  const diskAnchor = await readJsonIfExists(anchorPath);
  let head = verifyAuditChain(auditRows, { anchor: diskAnchor });
  if (trustedAnchor) {
    verifyAuditChain(auditRows, { anchor: trustedAnchor });
  }

  let lastHash = head.hash;
  let auditRowsLength = head.seq;
  if (!diskAnchor || diskAnchor.seq < auditRowsLength) {
    await writeAtomicJson(anchorPath, { seq: auditRowsLength, hash: lastHash });
  }

  const quota = new Map();
  const acceptedReceiptIds = new Set();
  for (const row of auditRows) {
    if (row.decision === 'accepted') {
      if (row.receiptId) acceptedReceiptIds.add(row.receiptId);
      const current = quota.get(row.identity) || { count: 0, bytes: 0 };
      current.count += 1;
      current.bytes += row.size;
      quota.set(row.identity, current);
    }
  }

  async function appendAuditUnlocked(record) {
    const body = { ...record, seq: auditRowsLength + 1, prev: lastHash, ts: new Date(now()).toISOString() };
    const hash = sha256(`${lastHash}\n${canonical(body)}`);
    const row = { ...body, hash };
    await appendJson(auditPath, row);
    lastHash = hash;
    auditRowsLength += 1;
    await writeAtomicJson(anchorPath, { seq: auditRowsLength, hash: lastHash });
    return row;
  }

  // Load idempotency log and reconcile any crash between idempotency.jsonl and audit.jsonl.
  const idempotency = new Map();
  const receiptById = new Map();
  const idemRows = await readJsonl(idemPath);
  for (const row of idemRows) {
    const rowPrincipal = row.principal || row.receipt?.identity;
    if (!rowPrincipal || !row.key || !row.receipt?.id) continue;
    const sk = scopedIdemKey(rowPrincipal, row.key);
    if (!acceptedReceiptIds.has(row.receipt.id)) {
      const blobPath = join(blobsDir, row.receipt.sha256);
      if (await pathExists(blobPath)) {
        const blobData = await readFile(blobPath);
        if (sha256(blobData) === row.receipt.sha256) {
          await appendAuditUnlocked({
            decision: 'accepted',
            identity: rowPrincipal,
            recipient: row.receipt.recipient,
            fileName: row.receipt.fileName,
            contentType: row.receipt.contentType,
            size: row.receipt.size,
            sha256: row.receipt.sha256,
            scan: row.receipt.scan || 'recovered',
            receiptId: row.receipt.id,
            recovered: true,
          });
          acceptedReceiptIds.add(row.receipt.id);
          const current = quota.get(rowPrincipal) || { count: 0, bytes: 0 };
          current.count += 1;
          current.bytes += row.receipt.size;
          quota.set(rowPrincipal, current);
        } else {
          continue;
        }
      } else {
        // Blob never committed; drop uncommitted idempotency row.
        continue;
      }
    }
    idempotency.set(sk, { ...row, principal: rowPrincipal });
    receiptById.set(row.receipt.id, row.receipt);
  }

  // Load durable delivery outbox state.
  const deliveries = new Map();
  const deliveryByKey = new Map();
  for (const row of await readJsonl(deliveriesPath)) {
    if (row && row.deliveryId) {
      deliveries.set(row.deliveryId, row);
      if (row.scopedDeliveryKey) deliveryByKey.set(row.scopedDeliveryKey, row.deliveryId);
    }
  }

  // Deterministic serialization mutex for all state-mutating operations.
  let stateLock = Promise.resolve();
  function withStateLock(fn) {
    const next = stateLock.then(fn, fn);
    stateLock = next.then(() => undefined, () => undefined);
    return next;
  }

  const inFlightKeys = new Map();
  const rateBuckets = new Map();

  function authenticate(req) {
    const auth = String(req.headers.authorization || '');
    if (!auth.startsWith('Bearer ')) return null;
    const supplied = auth.slice('Bearer '.length);
    let matched = null;
    for (const cred of boundCredentials) {
      if (safeTokenEqual(supplied, cred.token)) matched = cred;
    }
    return matched;
  }

  async function resolvePrincipal(req, cred) {
    const headerVal = req.headers['x-aift-identity'];
    if (headerVal === undefined || headerVal === '') {
      return cred.principal;
    }
    const declared = normalizeIdentity(String(headerVal));
    if (declared !== cred.principal) {
      await withStateLock(() => appendAuditUnlocked({
        decision: 'denied',
        identity: cred.principal,
        claimedIdentity: declared,
        reason: 'identity_mismatch',
      }));
      throw new AttachmentError('identity_mismatch', 403);
    }
    return cred.principal;
  }

  function rateLimitedUnlocked(identity) {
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
      if (!allowUnscanned || production) throw new AttachmentError('malware_scanner_unconfigured');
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

  async function readVerifiedBlob(receipt) {
    const blobPath = join(blobsDir, receipt.sha256);
    let data;
    try { data = await readFile(blobPath); }
    catch { throw new AttachmentError('blob_missing', 500); }
    if (sha256(data) !== receipt.sha256 || data.length !== receipt.size) {
      throw new AttachmentError('blob_integrity_failed', 500);
    }
    return data;
  }

  function isRecipientAllowed(cred, recipient) {
    if (serverAllowedRecipients && !serverAllowedRecipients.has(recipient)) return false;
    if (cred.allowedRecipients && !cred.allowedRecipients.has(recipient)) return false;
    return true;
  }

  async function handleSubmit(req, res, cred) {
    const raw = await readJson(req, limits.maxAttachmentBytes + 64 * 1024);
    let payload;
    try { payload = JSON.parse(raw.toString('utf8')); }
    catch { return json(res, 400, { error: 'body_not_json' }); }
    if (!payload || typeof payload !== 'object' || Array.isArray(payload)) {
      return json(res, 400, { error: 'body_not_object' });
    }

    const identity = await resolvePrincipal(req, cred);
    const key = payload.idempotencyKey;
    if (typeof key !== 'string' || !/^[A-Za-z0-9._:-]{8,128}$/.test(key)) {
      return json(res, 400, { error: 'idempotency_key_invalid' });
    }
    const recipient = normalizeRecipient(payload.recipient);
    if (!isRecipientAllowed(cred, recipient)) {
      await withStateLock(() => appendAuditUnlocked({
        decision: 'denied',
        identity,
        recipient,
        reason: 'recipient_not_authorized',
      }));
      return json(res, 403, { error: 'recipient_not_authorized' });
    }

    const forbidden = ['url', 'source', 'fetch', 'href', 'uri'];
    for (const field of forbidden) {
      if (field in payload) return json(res, 422, { error: 'ssrf_forbidden' });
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

    const sk = scopedIdemKey(identity, key);
    const payloadHash = sha256(canonical({
      principal: identity,
      key,
      recipient,
      fileName: payload.fileName,
      contentType: payload.contentType,
      size: payload.size,
      sha256: payload.sha256,
      data: payload.data,
    }));

    // Wait for any concurrent in-flight submission with the exact same (principal, idempotencyKey).
    while (inFlightKeys.has(sk)) {
      await inFlightKeys.get(sk);
    }

    let releaseKey;
    const keyPromise = new Promise((resolve) => { releaseKey = resolve; });
    inFlightKeys.set(sk, keyPromise);

    try {
      // Atomic pre-check: idempotency replay/conflict + rate limit.
      const preCheck = await withStateLock(async () => {
        const prior = idempotency.get(sk);
        if (prior) {
          if (prior.payloadHash !== payloadHash) return { status: 409, body: { error: 'idempotency_conflict' } };
          return { status: 200, body: { ...prior.receipt, replayed: true } };
        }
        if (rateLimitedUnlocked(identity)) {
          return { status: 429, body: { error: 'rate_limited' } };
        }
        return null;
      });
      if (preCheck) return json(res, preCheck.status, preCheck.body);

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
        await withStateLock(() => appendAuditUnlocked({
          decision: 'denied',
          identity,
          recipient,
          reason: err.reason,
          size: data.length,
        }));
        return json(res, err.status || 422, { error: err.reason });
      }

      // Scan in quarantine before committing durable state.
      const temp = join(quarantineDir, randomBytes(12).toString('hex'));
      await writeFile(temp, data, { mode: 0o600 });
      let scan = 'clean';
      try {
        scan = await runScan(temp);
      } catch (err) {
        await rm(temp, { force: true });
        if (!(err instanceof AttachmentError)) throw err;
        await withStateLock(() => appendAuditUnlocked({
          decision: 'denied',
          identity,
          recipient,
          reason: err.reason,
          size: data.length,
        }));
        return json(res, err.status || 422, { error: err.reason });
      }

      // Atomic commit under state lock: re-check idempotency + quota, persist blob/idem/audit/anchor.
      try {
        const committed = await withStateLock(async () => {
          const prior = idempotency.get(sk);
          if (prior) {
            if (prior.payloadHash !== payloadHash) return { status: 409, body: { error: 'idempotency_conflict' } };
            return { status: 200, body: { ...prior.receipt, replayed: true } };
          }
          const current = quota.get(identity) || { count: 0, bytes: 0 };
          if (current.count >= limits.maxCountPerIdentity || current.bytes + validated.size > limits.maxTotalBytesPerIdentity) {
            await appendAuditUnlocked({
              decision: 'denied',
              identity,
              recipient,
              reason: 'quota_exceeded',
              size: validated.size,
            });
            return { status: 429, body: { error: 'quota_exceeded' } };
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
          const idemRow = { principal: identity, key, payloadHash, receipt };
          await appendJson(idemPath, idemRow);
          idempotency.set(sk, idemRow);
          receiptById.set(receiptId, receipt);
          const audit = await appendAuditUnlocked({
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
          acceptedReceiptIds.add(receiptId);
          current.count += 1;
          current.bytes += validated.size;
          quota.set(identity, current);
          return { status: 201, body: { ...receipt, auditSeq: audit.seq, auditHash: audit.hash } };
        });
        return json(res, committed.status, committed.body);
      } finally {
        await rm(temp, { force: true });
      }
    } finally {
      inFlightKeys.delete(sk);
      releaseKey();
    }
  }

  async function saveDeliveryUnlocked(record) {
    deliveries.set(record.deliveryId, record);
    if (record.scopedDeliveryKey) deliveryByKey.set(record.scopedDeliveryKey, record.deliveryId);
    await appendJson(deliveriesPath, record);
    return record;
  }

  // In-process in-flight guard per deliveryId. A delivery whose transport send is
  // still running in THIS process is never started a second time by a concurrent
  // deliver or reconcile call; later callers join the existing attempt and observe
  // its result. The map is process-local, so an "attempting" record persisted by a
  // prior (crashed) process is not tracked here and is still recovered by reconcile.
  const inFlightDeliveries = new Map();

  function attemptDelivery(deliveryId) {
    const existing = inFlightDeliveries.get(deliveryId);
    if (existing) return existing;
    // Register synchronously, before any await, so there is no window in which a
    // second caller can miss the in-flight attempt.
    let resolveRun;
    let rejectRun;
    const tracked = new Promise((resolve, reject) => { resolveRun = resolve; rejectRun = reject; });
    inFlightDeliveries.set(deliveryId, tracked);
    runDeliveryAttempt(deliveryId).then(resolveRun, rejectRun);
    tracked.then(() => undefined, () => undefined).finally(() => {
      if (inFlightDeliveries.get(deliveryId) === tracked) inFlightDeliveries.delete(deliveryId);
    });
    return tracked;
  }

  async function runDeliveryAttempt(deliveryId) {
    const snapshot = await withStateLock(async () => {
      const rec = deliveries.get(deliveryId);
      if (!rec) return null;
      if (rec.status === 'smtp_accepted' || rec.status === 'failed_permanent') {
        return { done: true, record: rec };
      }
      const receipt = receiptById.get(rec.receiptId);
      if (!receipt) throw new AttachmentError('receipt_not_found', 404);
      const updated = {
        ...rec,
        status: 'attempting',
        attempts: rec.attempts + 1,
        lastAttemptAt: new Date(now()).toISOString(),
      };
      await saveDeliveryUnlocked(updated);
      return { done: false, record: updated, receipt };
    });

    if (!snapshot) throw new AttachmentError('not_found', 404);
    if (snapshot.done) return snapshot.record;

    const { record, receipt } = snapshot;
    if (!transport) {
      return withStateLock(async () => {
        const failed = {
          ...record,
          status: 'retry_scheduled',
          lastError: 'transport_unconfigured',
          nextRetryAt: now() + retryBaseDelayMs,
        };
        await saveDeliveryUnlocked(failed);
        await appendAuditUnlocked({
          decision: 'delivery_retry_scheduled',
          identity: record.identity,
          recipient: record.recipient,
          receiptId: record.receiptId,
          deliveryId: record.deliveryId,
          reason: 'transport_unconfigured',
          attempt: record.attempts,
        });
        return failed;
      });
    }

    let blobBytes;
    try {
      blobBytes = await readVerifiedBlob(receipt);
    } catch (err) {
      const reason = err instanceof AttachmentError ? err.reason : 'blob_integrity_failed';
      return withStateLock(async () => {
        const failed = {
          ...record,
          status: 'failed_permanent',
          lastError: reason,
          failedAt: new Date(now()).toISOString(),
        };
        await saveDeliveryUnlocked(failed);
        await appendAuditUnlocked({
          decision: 'delivery_failed',
          identity: record.identity,
          recipient: record.recipient,
          receiptId: record.receiptId,
          deliveryId: record.deliveryId,
          reason,
          attempt: record.attempts,
        });
        return failed;
      });
    }

    try {
      const transportResult = await transport.send({
        from: record.from,
        to: record.recipient,
        subject: record.subject,
        text: record.text,
        deliveryId: record.deliveryId,
        receiptId: record.receiptId,
        principal: record.identity,
        attachment: {
          fileName: receipt.fileName,
          contentType: receipt.contentType,
          sha256: receipt.sha256,
          size: receipt.size,
          data: blobBytes,
        },
      });

      return await withStateLock(async () => {
        const accepted = {
          ...record,
          status: 'smtp_accepted',
          lastError: null,
          nextRetryAt: null,
          acceptedAt: new Date(now()).toISOString(),
          transportResult,
        };
        await saveDeliveryUnlocked(accepted);
        await appendAuditUnlocked({
          decision: 'delivery_accepted',
          identity: record.identity,
          recipient: record.recipient,
          receiptId: record.receiptId,
          deliveryId: record.deliveryId,
          sha256: receipt.sha256,
          attempt: record.attempts,
          transport: transportResult.transport || 'custom',
          messageId: transportResult.messageId || null,
          queueMsgId: transportResult.queueMsgId ?? null,
        });
        return accepted;
      });
    } catch (err) {
      const transient = err instanceof TransportError ? err.transient : true;
      const reason = err instanceof TransportError ? err.reason : (err?.message || 'transport_error');
      const canRetry = transient && record.attempts < record.maxAttempts;
      return withStateLock(async () => {
        const nextState = canRetry ? {
          ...record,
          status: 'retry_scheduled',
          lastError: reason,
          nextRetryAt: now() + retryBaseDelayMs * (2 ** (record.attempts - 1)),
        } : {
          ...record,
          status: 'failed_permanent',
          lastError: reason,
          nextRetryAt: null,
          failedAt: new Date(now()).toISOString(),
        };
        await saveDeliveryUnlocked(nextState);
        await appendAuditUnlocked({
          decision: canRetry ? 'delivery_retry_scheduled' : 'delivery_failed',
          identity: record.identity,
          recipient: record.recipient,
          receiptId: record.receiptId,
          deliveryId: record.deliveryId,
          reason,
          attempt: record.attempts,
        });
        return nextState;
      });
    }
  }

  async function reconcileDeliveries({ force = false, principalFilter = null } = {}) {
    const dueIds = await withStateLock(async () => {
      const t = now();
      const ids = [];
      for (const rec of deliveries.values()) {
        if (principalFilter && rec.identity !== principalFilter) continue;
        // Skip deliveries currently in flight in this process; their own attempt
        // will record the outcome. Only leftover "attempting" rows from a prior
        // process (absent from the in-flight map) are recovered here.
        if (inFlightDeliveries.has(rec.deliveryId)) continue;
        if (rec.status === 'queued' || rec.status === 'attempting') {
          ids.push(rec.deliveryId);
        } else if (rec.status === 'retry_scheduled' && (force || (rec.nextRetryAt ?? 0) <= t)) {
          ids.push(rec.deliveryId);
        }
      }
      return ids;
    });
    const results = [];
    for (const id of dueIds) {
      results.push(await attemptDelivery(id));
    }
    return results;
  }

  function formatDeliveryResponse(receipt, delivery) {
    return {
      uploadReceipt: receipt,
      delivery: {
        deliveryId: delivery.deliveryId,
        receiptId: delivery.receiptId,
        status: delivery.status,
        attempts: delivery.attempts,
        maxAttempts: delivery.maxAttempts,
        nextRetryAt: delivery.nextRetryAt ?? null,
        lastError: delivery.lastError ?? null,
        createdAt: delivery.createdAt,
        acceptedAt: delivery.acceptedAt ?? null,
        failedAt: delivery.failedAt ?? null,
        transportResult: delivery.transportResult ?? null,
      },
      retrieval: delivery.retrieval || {
        status: 'unverified',
        retrievedAt: null,
        retrievedSha256: null,
        mailboxUid: null,
      },
    };
  }

  async function handleReceipt(req, res, cred, id) {
    const identity = await resolvePrincipal(req, cred);
    if (!/^[0-9a-f]{64}$/.test(id)) return json(res, 404, { error: 'not_found' });
    const receipt = receiptById.get(id);
    if (!receipt) return json(res, 404, { error: 'not_found' });
    if (receipt.identity !== identity) {
      await withStateLock(() => appendAuditUnlocked({
        decision: 'denied',
        identity,
        receiptId: id,
        reason: 'principal_forbidden',
      }));
      return json(res, 403, { error: 'principal_forbidden' });
    }
    return json(res, 200, receipt);
  }

  async function handleDeliver(req, res, cred, id) {
    const identity = await resolvePrincipal(req, cred);
    if (!/^[0-9a-f]{64}$/.test(id)) return json(res, 404, { error: 'not_found' });
    const receipt = receiptById.get(id);
    if (!receipt) return json(res, 404, { error: 'not_found' });
    if (receipt.identity !== identity) {
      await withStateLock(() => appendAuditUnlocked({
        decision: 'denied',
        identity,
        receiptId: id,
        reason: 'principal_forbidden',
      }));
      return json(res, 403, { error: 'principal_forbidden' });
    }

    const raw = await readJson(req, 64 * 1024);
    let body = {};
    if (raw.length > 0) {
      try { body = JSON.parse(raw.toString('utf8')); }
      catch { return json(res, 400, { error: 'body_not_json' }); }
      if (!body || typeof body !== 'object' || Array.isArray(body)) {
        return json(res, 400, { error: 'body_not_object' });
      }
    }

    const deliveryKey = typeof body.deliveryKey === 'string' && /^[A-Za-z0-9._:-]{4,128}$/.test(body.deliveryKey)
      ? body.deliveryKey
      : id;
    const scopedDeliveryKey = scopedIdemKey(identity, deliveryKey);
    const from = body.from || defaultFrom;
    const subject = typeof body.subject === 'string' && body.subject.trim()
      ? body.subject.trim()
      : `Federation Mail attachment: ${receipt.fileName}`;
    const text = typeof body.text === 'string' && body.text.trim()
      ? body.text
      : `Verified Federation Mail attachment ${receipt.fileName} (sha256: ${receipt.sha256}).`;
    const maxAttempts = Number.isInteger(body.maxAttempts) && body.maxAttempts >= 1 && body.maxAttempts <= 10
      ? body.maxAttempts
      : defaultMaxDeliveryAttempts;

    const deliveryId = await withStateLock(async () => {
      const existingId = deliveryByKey.get(scopedDeliveryKey);
      if (existingId && deliveries.has(existingId)) return existingId;
      const newId = sha256(`delivery|${identity}|${id}|${deliveryKey}`);
      const rec = {
        deliveryId: newId,
        scopedDeliveryKey,
        receiptId: id,
        identity,
        recipient: receipt.recipient,
        from,
        subject,
        text,
        status: 'queued',
        attempts: 0,
        maxAttempts,
        nextRetryAt: null,
        lastError: null,
        createdAt: new Date(now()).toISOString(),
        acceptedAt: null,
        failedAt: null,
        transportResult: null,
        retrieval: {
          status: 'unverified',
          retrievedAt: null,
          retrievedSha256: null,
          mailboxUid: null,
        },
      };
      await saveDeliveryUnlocked(rec);
      await appendAuditUnlocked({
        decision: 'delivery_queued',
        identity,
        recipient: receipt.recipient,
        receiptId: id,
        deliveryId: newId,
        sha256: receipt.sha256,
      });
      return newId;
    });

    const finalRecord = await attemptDelivery(deliveryId);
    const status = finalRecord.status === 'smtp_accepted' ? 200
      : finalRecord.status === 'failed_permanent' ? 502 : 202;
    return json(res, status, formatDeliveryResponse(receipt, finalRecord));
  }

  async function handleGetDelivery(req, res, cred, deliveryId) {
    const identity = await resolvePrincipal(req, cred);
    if (!/^[0-9a-f]{64}$/.test(deliveryId)) return json(res, 404, { error: 'not_found' });
    const rec = deliveries.get(deliveryId);
    if (!rec) return json(res, 404, { error: 'not_found' });
    if (rec.identity !== identity) {
      await withStateLock(() => appendAuditUnlocked({
        decision: 'denied',
        identity,
        deliveryId,
        reason: 'principal_forbidden',
      }));
      return json(res, 403, { error: 'principal_forbidden' });
    }
    const receipt = receiptById.get(rec.receiptId);
    return json(res, 200, formatDeliveryResponse(receipt, rec));
  }

  async function handleRecordRetrieval(req, res, cred, deliveryId) {
    const identity = await resolvePrincipal(req, cred);
    if (!/^[0-9a-f]{64}$/.test(deliveryId)) return json(res, 404, { error: 'not_found' });
    const rec = deliveries.get(deliveryId);
    if (!rec) return json(res, 404, { error: 'not_found' });
    if (rec.identity !== identity) {
      await withStateLock(() => appendAuditUnlocked({
        decision: 'denied',
        identity,
        deliveryId,
        reason: 'principal_forbidden',
      }));
      return json(res, 403, { error: 'principal_forbidden' });
    }
    const raw = await readJson(req, 16 * 1024);
    let body;
    try { body = JSON.parse(raw.toString('utf8')); }
    catch { return json(res, 400, { error: 'body_not_json' }); }
    const receipt = receiptById.get(rec.receiptId);
    if (!receipt) return json(res, 404, { error: 'not_found' });
    if (typeof body.retrievedSha256 !== 'string' || body.retrievedSha256.toLowerCase() !== receipt.sha256) {
      return json(res, 422, { error: 'retrieval_hash_mismatch' });
    }
    const updated = await withStateLock(async () => {
      const current = deliveries.get(deliveryId);
      const next = {
        ...current,
        retrieval: {
          status: 'retrieved',
          retrievedAt: new Date(now()).toISOString(),
          retrievedSha256: receipt.sha256,
          mailboxUid: body.mailboxUid ?? null,
        },
      };
      await saveDeliveryUnlocked(next);
      await appendAuditUnlocked({
        decision: 'delivery_retrieved',
        identity,
        recipient: current.recipient,
        receiptId: current.receiptId,
        deliveryId,
        sha256: receipt.sha256,
        mailboxUid: body.mailboxUid ?? null,
      });
      return next;
    });
    return json(res, 200, formatDeliveryResponse(receipt, updated));
  }

  const server = createServer(async (req, res) => {
    try {
      const url = new URL(req.url || '/', 'http://localhost');
      if (req.method === 'GET' && url.pathname === '/healthz') {
        return json(res, 200, {
          status: 'ok',
          counts: Object.fromEntries(quota),
          auditHead: { seq: auditRowsLength, hash: lastHash },
          deliveries: deliveries.size,
          limits: {
            maxAttachmentBytes: limits.maxAttachmentBytes,
            maxTotalBytesPerIdentity: limits.maxTotalBytesPerIdentity,
            maxRatePerIdentity: limits.maxRatePerIdentity,
          },
        });
      }
      if (req.method === 'POST' && url.pathname === '/v1/attachments') {
        const cred = authenticate(req);
        if (!cred) return json(res, 401, { error: 'bearer_invalid' });
        return await handleSubmit(req, res, cred);
      }
      const deliverMatch = /^\/v1\/attachments\/([0-9a-f]{64})\/deliver$/.exec(url.pathname);
      if (req.method === 'POST' && deliverMatch) {
        const cred = authenticate(req);
        if (!cred) return json(res, 401, { error: 'bearer_invalid' });
        return await handleDeliver(req, res, cred, deliverMatch[1]);
      }
      if (req.method === 'GET' && url.pathname.startsWith('/v1/attachments/')) {
        const cred = authenticate(req);
        if (!cred) return json(res, 401, { error: 'bearer_invalid' });
        return await handleReceipt(req, res, cred, url.pathname.slice('/v1/attachments/'.length));
      }
      if (req.method === 'POST' && url.pathname === '/v1/deliveries/reconcile') {
        const cred = authenticate(req);
        if (!cred) return json(res, 401, { error: 'bearer_invalid' });
        const identity = await resolvePrincipal(req, cred);
        const reconciled = await reconcileDeliveries({ force: true, principalFilter: identity });
        return json(res, 200, { reconciled: reconciled.length, deliveries: reconciled });
      }
      const retrievalMatch = /^\/v1\/deliveries\/([0-9a-f]{64})\/retrieval$/.exec(url.pathname);
      if (req.method === 'POST' && retrievalMatch) {
        const cred = authenticate(req);
        if (!cred) return json(res, 401, { error: 'bearer_invalid' });
        return await handleRecordRetrieval(req, res, cred, retrievalMatch[1]);
      }
      if (req.method === 'GET' && url.pathname.startsWith('/v1/deliveries/')) {
        const cred = authenticate(req);
        if (!cred) return json(res, 401, { error: 'bearer_invalid' });
        return await handleGetDelivery(req, res, cred, url.pathname.slice('/v1/deliveries/'.length));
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
    dirs: {
      blobs: blobsDir,
      quarantine: quarantineDir,
      audit: auditPath,
      anchor: anchorPath,
      idempotency: idemPath,
      deliveries: deliveriesPath,
    },
    limits,
    reconcileDeliveries,
    getAuditHead: () => ({ seq: auditRowsLength, hash: lastHash }),
  };
}

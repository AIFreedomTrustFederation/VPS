import { test } from 'node:test';
import assert from 'node:assert/strict';
import { mkdtemp, readFile, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { createHash } from 'node:crypto';
import { execFile } from 'node:child_process';
import { promisify } from 'node:util';
import { fileURLToPath } from 'node:url';
import { createAttachmentServer, verifyAuditChain, GENESIS } from '../src/server.mjs';
import { TransportError } from '../src/transport.mjs';
import { MoxClient } from '../../relay/src/mox-client.mjs';
import { DEFAULT_LIMITS } from '../src/validate.mjs';

const execFileAsync = promisify(execFile);
const CLI_PATH = fileURLToPath(new URL('../src/cli.mjs', import.meta.url));

function makePdf(tag = 'v16') {
  return Buffer.from(`%PDF-1.4\n1 0 obj<</Type/Catalog>>endobj\ntrailer<<>>\n%%EOF\n${tag}\n`);
}

function submitPayload({ data, fileName = 'doc.pdf', contentType = 'application/pdf', key, recipient = 'reader@mail.aifreedomtrust.com' }) {
  return {
    idempotencyKey: key,
    recipient,
    fileName,
    contentType,
    size: data.length,
    sha256: createHash('sha256').update(data).digest('hex'),
    data: data.toString('base64'),
  };
}

// ---------------------------------------------------------------------------
// Finding 1: Attachment CLI identity propagation + real CLI-to-server test
// ---------------------------------------------------------------------------
test('V16-F1: real CLI subprocess propagates identity properly and rejects mismatch', async (t) => {
  const dataDir = await mkdtemp(join(tmpdir(), 'aift-v16-cli-'));
  t.after(() => rm(dataDir, { recursive: true, force: true }));

  const token = 'cli-principal-token-' + 'a'.repeat(32);
  const tokenFile = join(dataDir, 'cli.token');
  await writeFile(tokenFile, token, { mode: 0o600 });
  const pdfPath = join(dataDir, 'edition.pdf');
  const pdfBytes = makePdf('cli-roundtrip');
  await writeFile(pdfPath, pdfBytes);

  const sent = [];
  const transport = {
    async send(msg) {
      sent.push(msg);
      return { transport: 'mock-mox', queueMsgId: 42, messageId: '<cli-42@mail.aifreedomtrust.com>' };
    },
  };

  const srv = await createAttachmentServer({
    dataDir,
    credentials: [{
      token,
      principal: 'fiam:booksmith-cli',
      allowedRecipients: ['reader@mail.aifreedomtrust.com'],
    }],
    scanCommand: '/bin/true',
    transport,
  });
  await new Promise((resolve) => srv.server.listen(0, '127.0.0.1', resolve));
  t.after(() => new Promise((resolve) => srv.server.close(resolve)));
  const baseUrl = `http://127.0.0.1:${srv.server.address().port}`;

  // 1. Submit via real CLI subprocess with matching --identity
  const submitOut = await execFileAsync(process.execPath, [
    CLI_PATH, 'submit',
    '--file', pdfPath,
    '--recipient', 'reader@mail.aifreedomtrust.com',
    '--identity', 'fiam:booksmith-cli',
    '--key', 'cli-submit-key-001',
    '--base-url', baseUrl,
    '--token-file', tokenFile,
  ]);
  const receipt = JSON.parse(submitOut.stdout);
  assert.equal(receipt.status, 'accepted');
  assert.equal(receipt.identity, 'fiam:booksmith-cli');
  assert.equal(receipt.sha256, createHash('sha256').update(pdfBytes).digest('hex'));

  // 2. Receipt lookup via real CLI subprocess
  const receiptOut = await execFileAsync(process.execPath, [
    CLI_PATH, 'receipt',
    '--id', receipt.id,
    '--identity', 'fiam:booksmith-cli',
    '--base-url', baseUrl,
    '--token-file', tokenFile,
  ]);
  assert.equal(JSON.parse(receiptOut.stdout).id, receipt.id);

  // 3. Deliver via real CLI subprocess
  const deliverOut = await execFileAsync(process.execPath, [
    CLI_PATH, 'deliver',
    '--id', receipt.id,
    '--from', 'booksmith@mail.aifreedomtrust.com',
    '--subject', 'CLI PDF Delivery',
    '--identity', 'fiam:booksmith-cli',
    '--base-url', baseUrl,
    '--token-file', tokenFile,
  ]);
  const delivered = JSON.parse(deliverOut.stdout);
  assert.equal(delivered.delivery.status, 'smtp_accepted');
  assert.equal(delivered.retrieval.status, 'unverified');
  assert.equal(sent.length, 1);
  assert.equal(sent[0].attachment.sha256, receipt.sha256);

  // 4. Mismatched --identity must fail closed (403 identity_mismatch)
  await assert.rejects(() => execFileAsync(process.execPath, [
    CLI_PATH, 'submit',
    '--file', pdfPath,
    '--recipient', 'reader@mail.aifreedomtrust.com',
    '--identity', 'fiam:impersonated-principal',
    '--key', 'cli-submit-key-002',
    '--base-url', baseUrl,
    '--token-file', tokenFile,
  ]), (err) => {
    assert.match(err.stderr, /identity_mismatch/);
    return true;
  });
});

// ---------------------------------------------------------------------------
// Finding 2: FIAM principal binding, recipient grants & cross-principal denial
// ---------------------------------------------------------------------------
test('V16-F2: credentials bind to FIAM principals and deny cross-principal access', async (t) => {
  const dataDir = await mkdtemp(join(tmpdir(), 'aift-v16-fiam-'));
  t.after(() => rm(dataDir, { recursive: true, force: true }));

  // Unbound tokenFile without principal must fail closed
  const legacyToken = join(dataDir, 'unbound.token');
  await writeFile(legacyToken, 'unbound-token-' + 'z'.repeat(32), { mode: 0o600 });
  await assert.rejects(() => createAttachmentServer({
    dataDir,
    tokenFile: legacyToken,
    scanCommand: '/bin/true',
  }), /principal_binding_required/);

  const tokenA = 'fiam-token-alpha-' + 'a'.repeat(32);
  const tokenB = 'fiam-token-bravo-' + 'b'.repeat(32);
  const srv = await createAttachmentServer({
    dataDir,
    credentials: [
      { token: tokenA, principal: 'fiam:alpha', allowedRecipients: ['alpha-rcpt@mail.aifreedomtrust.com'] },
      { token: tokenB, principal: 'fiam:bravo', allowedRecipients: ['bravo-rcpt@mail.aifreedomtrust.com'] },
    ],
    scanCommand: '/bin/true',
    transport: { async send() { return { transport: 'mock', queueMsgId: 1 }; } },
  });
  await new Promise((resolve) => srv.server.listen(0, '127.0.0.1', resolve));
  t.after(() => new Promise((resolve) => srv.server.close(resolve)));
  const baseUrl = `http://127.0.0.1:${srv.server.address().port}`;

  // Principal A cannot spoof Principal B via header
  const spoof = await fetch(`${baseUrl}/v1/attachments`, {
    method: 'POST',
    headers: { authorization: `Bearer ${tokenA}`, 'content-type': 'application/json', 'x-aift-identity': 'fiam:bravo' },
    body: JSON.stringify(submitPayload({ data: makePdf('spoof'), key: 'shared-key-001', recipient: 'alpha-rcpt@mail.aifreedomtrust.com' })),
  });
  assert.equal(spoof.status, 403);
  assert.equal((await spoof.json()).error, 'identity_mismatch');

  // Principal A cannot send to Principal B's recipient grant
  const wrongRcpt = await fetch(`${baseUrl}/v1/attachments`, {
    method: 'POST',
    headers: { authorization: `Bearer ${tokenA}`, 'content-type': 'application/json' },
    body: JSON.stringify(submitPayload({ data: makePdf('a'), key: 'shared-key-001', recipient: 'bravo-rcpt@mail.aifreedomtrust.com' })),
  });
  assert.equal(wrongRcpt.status, 403);
  assert.equal((await wrongRcpt.json()).error, 'recipient_not_authorized');

  // Both Principal A and Principal B can use the exact same idempotencyKey independently
  const resA = await fetch(`${baseUrl}/v1/attachments`, {
    method: 'POST',
    headers: { authorization: `Bearer ${tokenA}`, 'content-type': 'application/json' },
    body: JSON.stringify(submitPayload({ data: makePdf('payload-A'), key: 'same-idem-key-001', recipient: 'alpha-rcpt@mail.aifreedomtrust.com' })),
  });
  assert.equal(resA.status, 201);
  const receiptA = await resA.json();
  assert.equal(receiptA.identity, 'fiam:alpha');

  const resB = await fetch(`${baseUrl}/v1/attachments`, {
    method: 'POST',
    headers: { authorization: `Bearer ${tokenB}`, 'content-type': 'application/json' },
    body: JSON.stringify(submitPayload({ data: makePdf('payload-B'), key: 'same-idem-key-001', recipient: 'bravo-rcpt@mail.aifreedomtrust.com' })),
  });
  assert.equal(resB.status, 201);
  const receiptB = await resB.json();
  assert.equal(receiptB.identity, 'fiam:bravo');
  assert.notEqual(receiptA.id, receiptB.id);

  // Principal B cannot read Principal A's receipt or trigger delivery on it
  const crossRead = await fetch(`${baseUrl}/v1/attachments/${receiptA.id}`, {
    headers: { authorization: `Bearer ${tokenB}` },
  });
  assert.equal(crossRead.status, 403);
  assert.equal((await crossRead.json()).error, 'principal_forbidden');

  const crossDeliver = await fetch(`${baseUrl}/v1/attachments/${receiptA.id}/deliver`, {
    method: 'POST',
    headers: { authorization: `Bearer ${tokenB}`, 'content-type': 'application/json' },
    body: JSON.stringify({}),
  });
  assert.equal(crossDeliver.status, 403);
  assert.equal((await crossDeliver.json()).error, 'principal_forbidden');
});

// ---------------------------------------------------------------------------
// Finding 3: Audit-chain continuity, sequence, prev linkage & anchor truncation
// ---------------------------------------------------------------------------
test('V16-F3: audit chain rejects broken prev linkage, seq gaps, and truncation against anchor', async (t) => {
  const dataDir = await mkdtemp(join(tmpdir(), 'aift-v16-audit-'));
  t.after(() => rm(dataDir, { recursive: true, force: true }));

  const token = 'audit-token-' + 'c'.repeat(32);
  const srv = await createAttachmentServer({
    dataDir,
    credentials: [{ token, principal: 'fiam:auditor' }],
    scanCommand: '/bin/true',
  });
  await new Promise((resolve) => srv.server.listen(0, '127.0.0.1', resolve));
  const baseUrl = `http://127.0.0.1:${srv.server.address().port}`;

  for (let i = 1; i <= 3; i += 1) {
    const r = await fetch(`${baseUrl}/v1/attachments`, {
      method: 'POST',
      headers: { authorization: `Bearer ${token}`, 'content-type': 'application/json' },
      body: JSON.stringify(submitPayload({ data: makePdf(`row-${i}`), key: `audit-key-00${i}` })),
    });
    assert.equal(r.status, 201);
  }
  const trustedAnchor = srv.getAuditHead();
  assert.equal(trustedAnchor.seq, 3);
  await new Promise((resolve) => srv.server.close(resolve));

  const auditPath = join(dataDir, 'audit.jsonl');
  const originalText = await readFile(auditPath, 'utf8');
  const rows = originalText.trim().split('\n').map((l) => JSON.parse(l));

  // 1. Break prev linkage on row 2 (even with recomputed valid self-hash!)
  const brokenPrev = structuredClone(rows);
  const { hash: _h2, ...body2 } = brokenPrev[1];
  body2.prev = 'f'.repeat(64);
  brokenPrev[1] = { ...body2, hash: createHash('sha256').update(`${body2.prev}\n${JSON.stringify(body2)}`).digest('hex') };
  assert.throws(() => verifyAuditChain(brokenPrev), /audit_prev_mismatch/);

  // 2. Break seq monotonicity
  const brokenSeq = structuredClone(rows);
  const { hash: _h3, ...body3 } = brokenSeq[2];
  body3.seq = 99;
  brokenSeq[2] = { ...body3, hash: createHash('sha256').update(`${body3.prev}\n${JSON.stringify(body3)}`).digest('hex') };
  assert.throws(() => verifyAuditChain(brokenSeq), /audit_sequence_mismatch/);

  // 3. Truncate audit log on disk -> startup must fail closed against audit.anchor.json
  await writeFile(auditPath, `${JSON.stringify(rows[0])}\n${JSON.stringify(rows[1])}\n`);
  await assert.rejects(() => createAttachmentServer({
    dataDir,
    credentials: [{ token, principal: 'fiam:auditor' }],
    scanCommand: '/bin/true',
  }), /audit_chain_truncated/);

  // 4. Even if disk anchor is deleted, external trustedAnchor rejects truncation
  await rm(join(dataDir, 'audit.anchor.json'), { force: true });
  await assert.rejects(() => createAttachmentServer({
    dataDir,
    credentials: [{ token, principal: 'fiam:auditor' }],
    scanCommand: '/bin/true',
    trustedAnchor,
  }), /audit_chain_truncated/);

  // 5. Restore full audit log -> startup succeeds and verifies against trustedAnchor
  await writeFile(auditPath, originalText);
  const restored = await createAttachmentServer({
    dataDir,
    credentials: [{ token, principal: 'fiam:auditor' }],
    scanCommand: '/bin/true',
    trustedAnchor,
  });
  assert.equal(restored.getAuditHead().seq, 3);
  assert.equal(restored.getAuditHead().hash, trustedAnchor.hash);
});

// ---------------------------------------------------------------------------
// Finding 4: Atomic concurrent submissions & crash recovery
// ---------------------------------------------------------------------------
test('V16-F4: concurrent submissions enforce exact quota, idempotency, and unbroken audit chain', async (t) => {
  const dataDir = await mkdtemp(join(tmpdir(), 'aift-v16-conc-'));
  t.after(() => rm(dataDir, { recursive: true, force: true }));

  const token = 'conc-token-' + 'd'.repeat(32);
  const srv = await createAttachmentServer({
    dataDir,
    credentials: [{ token, principal: 'fiam:concurrent' }],
    scanCommand: '/bin/true',
    limits: {
      ...DEFAULT_LIMITS,
      maxCountPerIdentity: 3,
      maxRatePerIdentity: 50,
      maxTotalBytesPerIdentity: 50 * 1024 * 1024,
    },
  });
  await new Promise((resolve) => srv.server.listen(0, '127.0.0.1', resolve));
  t.after(() => new Promise((resolve) => srv.server.close(resolve)));
  const baseUrl = `http://127.0.0.1:${srv.server.address().port}`;

  // Fire 6 simultaneous requests with the EXACT same idempotencyKey -> 1 created, 5 replayed, quota = 1
  const sameData = makePdf('same-concurrent');
  const dupResponses = await Promise.all(Array.from({ length: 6 }, () => fetch(`${baseUrl}/v1/attachments`, {
    method: 'POST',
    headers: { authorization: `Bearer ${token}`, 'content-type': 'application/json' },
    body: JSON.stringify(submitPayload({ data: sameData, key: 'concurrent-dup-key-1' })),
  }).then(async (r) => ({ status: r.status, body: await r.json() }))));

  assert.equal(dupResponses.filter((r) => r.status === 201).length, 1);
  assert.equal(dupResponses.filter((r) => r.status === 200 && r.body.replayed === true).length, 5);
  const uniqueIds = new Set(dupResponses.map((r) => r.body.id));
  assert.equal(uniqueIds.size, 1);

  // Fire 8 more distinct concurrent requests -> only 2 more can fit in quota of 3, 6 must get 429 quota_exceeded
  const raceResponses = await Promise.all(Array.from({ length: 8 }, (_, idx) => fetch(`${baseUrl}/v1/attachments`, {
    method: 'POST',
    headers: { authorization: `Bearer ${token}`, 'content-type': 'application/json' },
    body: JSON.stringify(submitPayload({ data: makePdf(`race-${idx}`), key: `concurrent-race-key-${idx}` })),
  }).then(async (r) => ({ status: r.status, body: await r.json() }))));

  assert.equal(raceResponses.filter((r) => r.status === 201).length, 2);
  assert.equal(raceResponses.filter((r) => r.status === 429 && r.body.error === 'quota_exceeded').length, 6);

  // Verify audit chain continuity on disk
  const auditRows = (await readFile(join(dataDir, 'audit.jsonl'), 'utf8')).trim().split('\n').map((l) => JSON.parse(l));
  const anchor = JSON.parse(await readFile(join(dataDir, 'audit.anchor.json'), 'utf8'));
  const verified = verifyAuditChain(auditRows, { anchor });
  assert.equal(verified.seq, 9); // 1 dup + 2 accepted + 6 quota_exceeded denied
  assert.equal(auditRows.filter((r) => r.decision === 'accepted').length, 3);
});

test('V16-F4b: crash recovery reconciles orphaned quarantine, uncommitted idem row, and lagging anchor', async (t) => {
  const dataDir = await mkdtemp(join(tmpdir(), 'aift-v16-crash-'));
  t.after(() => rm(dataDir, { recursive: true, force: true }));

  const token = 'crash-token-' + 'e'.repeat(32);
  const srv1 = await createAttachmentServer({
    dataDir,
    credentials: [{ token, principal: 'fiam:crash' }],
    scanCommand: '/bin/true',
  });
  await new Promise((resolve) => srv1.server.listen(0, '127.0.0.1', resolve));
  const baseUrl1 = `http://127.0.0.1:${srv1.server.address().port}`;

  const r1 = await fetch(`${baseUrl1}/v1/attachments`, {
    method: 'POST',
    headers: { authorization: `Bearer ${token}`, 'content-type': 'application/json' },
    body: JSON.stringify(submitPayload({ data: makePdf('before-crash'), key: 'crash-key-001' })),
  });
  assert.equal(r1.status, 201);
  await new Promise((resolve) => srv1.server.close(resolve));

  // Simulate crash artifacts:
  // (a) orphaned quarantine file
  await writeFile(join(dataDir, 'quarantine', 'orphan-file'), 'temp');
  // (b) blob + idempotency.jsonl row written, but process crashed before audit.jsonl append
  const recBytes = makePdf('recovered-after-crash');
  const recSha = createHash('sha256').update(recBytes).digest('hex');
  await writeFile(join(dataDir, 'blobs', recSha), recBytes, { mode: 0o600 });
  const recReceiptId = createHash('sha256').update(`fiam:crash|reader@mail.aifreedomtrust.com|crash-key-002|${recSha}|${recBytes.length}`).digest('hex');
  const crashIdem = {
    principal: 'fiam:crash',
    key: 'crash-key-002',
    payloadHash: '0'.repeat(64),
    receipt: {
      id: recReceiptId,
      status: 'accepted',
      sha256: recSha,
      size: recBytes.length,
      fileName: 'recovered.pdf',
      contentType: 'application/pdf',
      recipient: 'reader@mail.aifreedomtrust.com',
      identity: 'fiam:crash',
      scan: 'clean',
      createdAt: new Date().toISOString(),
    },
  };
  const prevIdem = await readFile(join(dataDir, 'idempotency.jsonl'), 'utf8');
  await writeFile(join(dataDir, 'idempotency.jsonl'), `${prevIdem}${JSON.stringify(crashIdem)}\n`);
  // (c) lagging anchor (still at seq 0 / GENESIS)
  await writeFile(join(dataDir, 'audit.anchor.json'), JSON.stringify({ seq: 0, hash: GENESIS }) + '\n');

  // Restart server -> must recover cleanly
  const srv2 = await createAttachmentServer({
    dataDir,
    credentials: [{ token, principal: 'fiam:crash' }],
    scanCommand: '/bin/true',
  });
  assert.equal(srv2.getAuditHead().seq, 2);
  const recoveredAudit = (await readFile(join(dataDir, 'audit.jsonl'), 'utf8')).trim().split('\n').map((l) => JSON.parse(l));
  assert.equal(recoveredAudit[1].recovered, true);
  assert.equal(recoveredAudit[1].receiptId, recReceiptId);
  const updatedAnchor = JSON.parse(await readFile(join(dataDir, 'audit.anchor.json'), 'utf8'));
  assert.equal(updatedAnchor.seq, 2);
  assert.equal(updatedAnchor.hash, recoveredAudit[1].hash);
});

// ---------------------------------------------------------------------------
// Finding 5 / V17: Fail-closed production scanner, retry reconciliation, MoxClient
// ---------------------------------------------------------------------------
test('V16-F5/V17: production forbids unscanned mode; outbox retries transiently and distinguishes states', async (t) => {
  const dataDir = await mkdtemp(join(tmpdir(), 'aift-v17-outbox-'));
  t.after(() => rm(dataDir, { recursive: true, force: true }));

  const token = 'outbox-token-' + 'f'.repeat(32);

  // Production must refuse allowUnscanned: true
  await assert.rejects(() => createAttachmentServer({
    dataDir,
    credentials: [{ token, principal: 'fiam:booksmith' }],
    allowUnscanned: true,
    production: true,
  }), /malware_scanner_required_in_production/);

  let callCount = 0;
  const transport = {
    async send(msg) {
      callCount += 1;
      if (callCount === 1) {
        throw new TransportError('smtp_code_421', { transient: true, status: 421 });
      }
      return { transport: 'mock-smtp', smtpCode: 250, messageId: '<ok-2@mail.aifreedomtrust.com>' };
    },
  };

  let nowMs = 1_700_000_000_000;
  const srv = await createAttachmentServer({
    dataDir,
    credentials: [{ token, principal: 'fiam:booksmith' }],
    scanCommand: '/bin/true',
    transport,
    retryBaseDelayMs: 50,
    now: () => nowMs,
  });
  await new Promise((resolve) => srv.server.listen(0, '127.0.0.1', resolve));
  t.after(() => new Promise((resolve) => srv.server.close(resolve)));
  const baseUrl = `http://127.0.0.1:${srv.server.address().port}`;

  // 1. Upload
  const pdfBytes = makePdf('retry-test');
  const up = await fetch(`${baseUrl}/v1/attachments`, {
    method: 'POST',
    headers: { authorization: `Bearer ${token}`, 'content-type': 'application/json' },
    body: JSON.stringify(submitPayload({ data: pdfBytes, key: 'outbox-key-001' })),
  });
  assert.equal(up.status, 201);
  const receipt = await up.json();

  // 2. First delivery attempt hits transient 421 -> 202 retry_scheduled
  const d1 = await fetch(`${baseUrl}/v1/attachments/${receipt.id}/deliver`, {
    method: 'POST',
    headers: { authorization: `Bearer ${token}`, 'content-type': 'application/json' },
    body: JSON.stringify({ from: 'booksmith@mail.aifreedomtrust.com', subject: 'Retry Test' }),
  });
  assert.equal(d1.status, 202);
  const d1Body = await d1.json();
  assert.equal(d1Body.uploadReceipt.status, 'accepted');
  assert.equal(d1Body.delivery.status, 'retry_scheduled');
  assert.equal(d1Body.delivery.attempts, 1);
  assert.equal(d1Body.retrieval.status, 'unverified');

  // 3. Reconcile after backoff -> succeeds with smtp_accepted
  nowMs += 1000;
  const reconciled = await srv.reconcileDeliveries();
  assert.equal(reconciled.length, 1);
  assert.equal(reconciled[0].status, 'smtp_accepted');
  assert.equal(reconciled[0].attempts, 2);

  // 4. Re-delivering the same deliveryKey is idempotent (no duplicate send!)
  const d2 = await fetch(`${baseUrl}/v1/attachments/${receipt.id}/deliver`, {
    method: 'POST',
    headers: { authorization: `Bearer ${token}`, 'content-type': 'application/json' },
    body: JSON.stringify({ from: 'booksmith@mail.aifreedomtrust.com', subject: 'Retry Test' }),
  });
  assert.equal(d2.status, 200);
  assert.equal(callCount, 2);

  // 5. Retrieval verification rejects wrong SHA-256 and accepts exact SHA-256
  const badRet = await fetch(`${baseUrl}/v1/deliveries/${d1Body.delivery.deliveryId}/retrieval`, {
    method: 'POST',
    headers: { authorization: `Bearer ${token}`, 'content-type': 'application/json' },
    body: JSON.stringify({ retrievedSha256: '0'.repeat(64) }),
  });
  assert.equal(badRet.status, 422);

  const okRet = await fetch(`${baseUrl}/v1/deliveries/${d1Body.delivery.deliveryId}/retrieval`, {
    method: 'POST',
    headers: { authorization: `Bearer ${token}`, 'content-type': 'application/json' },
    body: JSON.stringify({ retrievedSha256: receipt.sha256, mailboxUid: '42' }),
  });
  assert.equal(okRet.status, 200);
  const okRetBody = await okRet.json();
  assert.equal(okRetBody.retrieval.status, 'retrieved');
  assert.equal(okRetBody.retrieval.retrievedSha256, receipt.sha256);
});

test('V17: MoxClient.sendWithAttachments sends AttachedFiles over loopback webapi', async () => {
  let captured;
  const client = new MoxClient({
    baseUrl: 'http://127.0.0.1:8080/webapi/v0/',
    login: 'booksmith@mail.aifreedomtrust.com',
    password: 'secret-password',
    fetchImpl: async (url, init) => {
      captured = { url, init };
      return {
        status: 200,
        json: async () => ({ MessageID: '<mox-1@mail.aifreedomtrust.com>', Submissions: [{ QueueMsgID: 77 }] }),
      };
    },
  });
  const bytes = makePdf('mox-webapi');
  const res = await client.sendWithAttachments({
    from: { name: 'Booksmith', address: 'booksmith@mail.aifreedomtrust.com' },
    to: 'reader@mail.aifreedomtrust.com',
    subject: 'Aetherion PDF',
    text: 'Attached.',
    relayId: 'deliv-77',
    attachments: [{ name: 'aetherion.pdf', contentType: 'application/pdf', data: bytes }],
  });
  assert.equal(res.queueMsgId, 77);
  assert.equal(res.messageId, '<mox-1@mail.aifreedomtrust.com>');
  const params = new URLSearchParams(captured.init.body);
  const reqJson = JSON.parse(params.get('request'));
  assert.equal(reqJson.AttachedFiles.length, 1);
  assert.equal(reqJson.AttachedFiles[0].Name, 'aetherion.pdf');
  assert.equal(reqJson.AttachedFiles[0].ContentType, 'application/pdf');
  assert.equal(Buffer.from(reqJson.AttachedFiles[0].Data, 'base64').equals(bytes), true);
});

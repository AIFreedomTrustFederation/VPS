import { test } from 'node:test';
import assert from 'node:assert/strict';
import { createHash, randomBytes } from 'node:crypto';
import { mkdtemp, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { buildAetherionPdf, buildAetherionEpub, startLoopbackSmtpReceiver, runUnifiedLocalCommissioning } from '../../scripts/aift-mail-unified-commissioning-verify.mjs';
import { createAttachmentServer } from '../../attachment/src/server.mjs';
import { SmtpLoopbackTransport, TransportError } from '../../attachment/src/transport.mjs';
import { parseMultipartMime } from '../../attachment/src/mime.mjs';
import { publishPublication } from '../publish.mjs';
import { verifyCommissioningReceipt } from '../../commissioning/lease-receipt.mjs';

test('delivers Aetherion Second Genesis PDF and EPUB over real loopback SMTP/MIME with verified SHA-256 and Ed25519 receipt', async () => {
  const commitSha = '5c76dcbe08c801311aeca8ca622485a5f94f761b';
  const { signedReceipt, verification } = await runUnifiedLocalCommissioning({ expectedHeadCommit: commitSha });
  assert.equal(verification.verified, true);
  assert.equal(verification.acceptanceBoundary, 'LOCAL_ISOLATED_PRIVATE_COMMISSIONING_ONLY');
  assert.equal(signedReceipt.payload.evidence.publicInternetDeliveryVerified, false);
  assert.equal(signedReceipt.payload.evidence.deliveries.length, 2);
  assert.throws(() => verifyCommissioningReceipt(signedReceipt, { expectedHeadCommit: commitSha, requirePublicProduction: true }), /public_production_acceptance_required/);
});

test('V20.2 adversarial mail controls: anti-relay refusal, fail-closed scanner failure, and durable queue recovery', async () => {
  const workDir = await mkdtemp(join(tmpdir(), 'aift-v20-mail-adv-'));
  const smtp = await startLoopbackSmtpReceiver();
  let failScanSrv = null; let retrySrv = null;
  try {
    const pdfBytes = buildAetherionPdf();
    const pdfSha = createHash('sha256').update(pdfBytes).digest('hex');
    const pdfPath = join(workDir, 'Aetherion_Second_Genesis.pdf');
    await writeFile(pdfPath, pdfBytes);
    const tok1 = `tok-${randomBytes(16).toString('hex')}`;
    failScanSrv = await createAttachmentServer({
      dataDir: join(workDir, 'scan-fail'),
      credentials: [{ token: tok1, principal: 'fiam:booksmith', allowedRecipients: ['fiam-acceptance-01@mail.aifreedomtrust.com'] }],
      scanCommand: '/bin/false',
      transport: new SmtpLoopbackTransport({ host: '127.0.0.1', port: smtp.port, helo: 'mail.aifreedomtrust.com' }),
      defaultFrom: 'no-reply@mail.aifreedomtrust.com',
    });
    await new Promise((r) => failScanSrv.server.listen(0, '127.0.0.1', r));
    await assert.rejects(() => publishPublication({
      filePath: pdfPath, expectedSha256: pdfSha, recipient: 'fiam-acceptance-01@mail.aifreedomtrust.com',
      identity: 'fiam:booksmith', idempotencyKey: 'adv-scan-fail-1',
      attachmentBaseUrl: `http://127.0.0.1:${failScanSrv.server.address().port}`, token: tok1, deliver: true,
    }));
    assert.equal(smtp.received.length, 0);

    const tok2 = `tok-${randomBytes(16).toString('hex')}`;
    let attempts = 0;
    const realTransport = new SmtpLoopbackTransport({ host: '127.0.0.1', port: smtp.port, helo: 'mail.aifreedomtrust.com' });
    retrySrv = await createAttachmentServer({
      dataDir: join(workDir, 'queue-recovery'),
      credentials: [{ token: tok2, principal: 'fiam:booksmith', allowedRecipients: ['fiam-acceptance-01@mail.aifreedomtrust.com'] }],
      scanCommand: '/bin/true',
      transport: { async send(p) { attempts += 1; if (attempts === 1) throw new TransportError('smtp_temp_421', { transient: true, status: 421 }); return realTransport.send(p); } },
      defaultFrom: 'no-reply@mail.aifreedomtrust.com',
    });
    await new Promise((r) => retrySrv.server.listen(0, '127.0.0.1', r));
    const retryUrl = `http://127.0.0.1:${retrySrv.server.address().port}`;
    await assert.rejects(() => publishPublication({
      filePath: pdfPath, expectedSha256: pdfSha, recipient: 'untrusted-external@relay-target.example',
      identity: 'fiam:booksmith', idempotencyKey: 'adv-antirelay-1', attachmentBaseUrl: retryUrl, token: tok2, deliver: true,
    }));
    assert.equal(smtp.received.length, 0);

    const epubBytes = buildAetherionEpub();
    const epubSha = createHash('sha256').update(epubBytes).digest('hex');
    const epubPath = join(workDir, 'Aetherion_Second_Genesis.epub');
    await writeFile(epubPath, epubBytes);
    const first = await publishPublication({
      filePath: epubPath, expectedSha256: epubSha, recipient: 'fiam-acceptance-01@mail.aifreedomtrust.com',
      identity: 'fiam:booksmith', idempotencyKey: 'adv-queue-recover-1', attachmentBaseUrl: retryUrl, token: tok2, deliver: true,
    });
    assert.equal(first.delivery?.status, 'retry_scheduled');
    await new Promise((r) => setTimeout(r, 260));
    const retryRes = await fetch(`${retryUrl}/v1/deliveries/reconcile`, {
      method: 'POST', headers: { authorization: `Bearer ${tok2}`, 'content-type': 'application/json' }, body: JSON.stringify({ force: true }),
    });
    assert.equal(retryRes.ok, true);
    const retried = await retryRes.json();
    assert.equal(retried.reconciled, 1);
    assert.equal(retried.deliveries[0].status, 'smtp_accepted');
    assert.equal(parseMultipartMime(smtp.received[0].raw).attachments[0].sha256, epubSha);
  } finally {
    if (failScanSrv) await new Promise((r) => failScanSrv.server.close(r));
    if (retrySrv) await new Promise((r) => retrySrv.server.close(r));
    await smtp.close();
    await rm(workDir, { recursive: true, force: true });
  }
});

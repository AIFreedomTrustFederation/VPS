#!/usr/bin/env node
// Unified Federation Mail commissioning verification (V19):
// Exercises real RFC 5321 loopback SMTP + RFC 5322 multipart/mixed MIME delivery
// for Aetherion Second Genesis PDF & EPUB publications, verifies byte-for-byte
// SHA-256 parity, validates the RFC 7489/8460/8461 mail DNS manifest, enforces
// a mandatory <=600-second Monolithic0de lease bound to the exact HEAD commit,
// and emits an Ed25519 signed commissioning receipt explicitly scoped to
// LOCAL_ISOLATED_PRIVATE_COMMISSIONING_ONLY (never conflated with public SMTP).

import { createHash, randomBytes } from 'node:crypto';
import { execFileSync } from 'node:child_process';
import { mkdtemp, readFile, rm, writeFile } from 'node:fs/promises';
import { createServer as createTcpServer } from 'node:net';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { createAttachmentServer, verifyAuditChain } from '../attachment/src/server.mjs';
import { SmtpLoopbackTransport } from '../attachment/src/transport.mjs';
import { parseMultipartMime } from '../attachment/src/mime.mjs';
import { publishPublication } from '../booksmith/publish.mjs';
import { buildManifest, validateManifest } from '../dns/manifest.mjs';
import {
  MAX_LEASE_TTL_SECONDS,
  createMonolithic0deLease,
  generateSigningKeyPair,
  signCommissioningReceipt,
  verifyCommissioningReceipt,
} from '../commissioning/lease-receipt.mjs';

function crc32(buf) {
  let c = 0xffffffff;
  for (const byte of buf) {
    c ^= byte;
    for (let k = 0; k < 8; k += 1) c = (c >>> 1) ^ (0xedb88320 & -(c & 1));
  }
  return (c ^ 0xffffffff) >>> 0;
}

function buildStoredZip(files) {
  const locals = [];
  const centrals = [];
  let offset = 0;
  for (const file of files) {
    const nameBuf = Buffer.from(file.name, 'utf8');
    const dataBuf = Buffer.isBuffer(file.data) ? file.data : Buffer.from(String(file.data), 'utf8');
    const crc = crc32(dataBuf);
    const lh = Buffer.alloc(30);
    lh.writeUInt32LE(0x04034b50, 0);
    lh.writeUInt16LE(20, 4);
    lh.writeUInt16LE(0, 6);
    lh.writeUInt16LE(0, 8);
    lh.writeUInt32LE(crc, 14);
    lh.writeUInt32LE(dataBuf.length, 18);
    lh.writeUInt32LE(dataBuf.length, 22);
    lh.writeUInt16LE(nameBuf.length, 26);
    lh.writeUInt16LE(0, 28);
    locals.push(lh, nameBuf, dataBuf);

    const ch = Buffer.alloc(46);
    ch.writeUInt32LE(0x02014b50, 0);
    ch.writeUInt16LE(20, 4);
    ch.writeUInt16LE(20, 6);
    ch.writeUInt16LE(0, 8);
    ch.writeUInt16LE(0, 10);
    ch.writeUInt32LE(crc, 16);
    ch.writeUInt32LE(dataBuf.length, 20);
    ch.writeUInt32LE(dataBuf.length, 24);
    ch.writeUInt16LE(nameBuf.length, 28);
    ch.writeUInt32LE(offset, 42);
    centrals.push(ch, nameBuf);

    offset += lh.length + nameBuf.length + dataBuf.length;
  }
  const cdBuf = Buffer.concat(centrals);
  const eocd = Buffer.alloc(22);
  eocd.writeUInt32LE(0x06054b50, 0);
  eocd.writeUInt16LE(files.length, 8);
  eocd.writeUInt16LE(files.length, 10);
  eocd.writeUInt32LE(cdBuf.length, 12);
  eocd.writeUInt32LE(offset, 16);
  return Buffer.concat([...locals, cdBuf, eocd]);
}

export function buildAetherionPdf(title = 'Aetherion - The Internet of Living Relationships, Second Genesis') {
  const safe = title.replace(/[()\\]/g, ' ');
  const stream = `BT /F1 14 Tf 54 720 Td (${safe}) Tj 0 -24 Td (AI Freedom Trust Federation - Native Mail Verification Copy) Tj ET`;
  const objects = [
    '1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj',
    '2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj',
    '3 0 obj << /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >> endobj',
    '4 0 obj << /Type /Font /Subtype /Type1 /BaseFont /Helvetica >> endobj',
    `5 0 obj << /Length ${Buffer.byteLength(stream, 'latin1')} >> stream\n${stream}\nendstream endobj`,
  ];
  let out = '%PDF-1.4\n';
  const offsets = [0];
  for (const obj of objects) {
    offsets.push(Buffer.byteLength(out, 'latin1'));
    out += `${obj}\n`;
  }
  const xrefOffset = Buffer.byteLength(out, 'latin1');
  out += `xref\n0 ${objects.length + 1}\n0000000000 65535 f \n`;
  for (let i = 1; i < offsets.length; i += 1) {
    out += `${String(offsets[i]).padStart(10, '0')} 00000 n \n`;
  }
  out += `trailer << /Size ${objects.length + 1} /Root 1 0 R >>\nstartxref\n${xrefOffset}\n%%EOF\n`;
  return Buffer.from(out, 'latin1');
}

export function buildAetherionEpub(title = 'Aetherion — The Internet of Living Relationships, Second Genesis') {
  return buildStoredZip([
    { name: 'mimetype', data: 'application/epub+zip' },
    {
      name: 'META-INF/container.xml',
      data: '<?xml version="1.0" encoding="UTF-8"?><container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles></container>',
    },
    {
      name: 'OEBPS/content.opf',
      data: `<?xml version="1.0" encoding="UTF-8"?><package xmlns="http://www.idpf.org/2007/opf" version="3.0"><metadata xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:title>${title}</dc:title><dc:language>en</dc:language></metadata><manifest><item id="c1" href="chapter1.xhtml" media-type="application/xhtml+xml"/></manifest><spine><itemref idref="c1"/></spine></package>`,
    },
    {
      name: 'OEBPS/chapter1.xhtml',
      data: `<?xml version="1.0" encoding="UTF-8"?><html xmlns="http://www.w3.org/1999/xhtml"><head><title>${title}</title></head><body><h1>${title}</h1><p>One living whole. Many sovereign expressions.</p></body></html>`,
    },
  ]);
}

export function startLoopbackSmtpReceiver() {
  const received = [];
  const server = createTcpServer((socket) => {
    let buf = '';
    let inData = false;
    let dataLines = [];
    let current = { from: null, to: [], raw: null };

    socket.write('220 mail.aifreedomtrust.com ESMTP AIFT-Local-Commissioning\r\n');
    socket.on('data', (chunk) => {
      buf += chunk.toString('latin1');
      while (true) {
        const idx = buf.indexOf('\r\n');
        if (idx === -1) break;
        const line = buf.slice(0, idx);
        buf = buf.slice(idx + 2);
        if (inData) {
          if (line === '.') {
            inData = false;
            current.raw = Buffer.from(dataLines.join('\r\n'), 'latin1');
            received.push({ ...current, uid: received.length + 1 });
            dataLines = [];
            current = { from: null, to: [], raw: null };
            socket.write('250 2.0.0 OK queued locally\r\n');
          } else {
            dataLines.push(line.startsWith('..') ? line.slice(1) : line);
          }
          continue;
        }
        const upper = line.toUpperCase();
        if (upper.startsWith('EHLO ') || upper.startsWith('HELO ')) {
          socket.write('250-mail.aifreedomtrust.com\r\n250 8BITMIME\r\n');
        } else if (upper.startsWith('MAIL FROM:')) {
          current.from = line.slice(10).trim();
          socket.write('250 2.1.0 OK\r\n');
        } else if (upper.startsWith('RCPT TO:')) {
          current.to.push(line.slice(8).trim());
          socket.write('250 2.1.5 OK\r\n');
        } else if (upper === 'DATA') {
          inData = true;
          socket.write('354 Start mail input; end with <CRLF>.<CRLF>\r\n');
        } else if (upper === 'QUIT') {
          socket.write('221 2.0.0 Bye\r\n');
          socket.end();
        } else {
          socket.write('250 OK\r\n');
        }
      }
    });
  });

  return new Promise((resolve, reject) => {
    server.once('error', reject);
    server.listen(0, '127.0.0.1', () => {
      resolve({
        port: server.address().port,
        received,
        close: () => new Promise((res) => server.close(res)),
      });
    });
  });
}

export async function runUnifiedLocalCommissioning({ expectedHeadCommit } = {}) {
  const commitSha = expectedHeadCommit || execFileSync('git', ['rev-parse', 'HEAD'], { encoding: 'utf8' }).trim();
  const workDir = await mkdtemp(join(tmpdir(), 'aift-mail-v19-'));
  let smtp = null;
  let attSrv = null;

  try {
    // 1. Validate provider-neutral RFC-compliant DNS manifest
    const dnsManifest = buildManifest({
      domain: 'mail.aifreedomtrust.com',
      mailHost: 'mail.aifreedomtrust.com',
      mxHost: 'mail.aifreedomtrust.com',
      ipv4: '203.0.113.10',
      spf: 'v=spf1 ip4:203.0.113.10 -all',
      dkim: 'v=DKIM1; k=ed25519; p=MCowBQYDK2VwAyEAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA==',
      dmarc: 'v=DMARC1; p=quarantine; rua=mailto:dmarc@aifreedomtrust.com',
      mtaSts: 'https://mta-sts.mail.aifreedomtrust.com/.well-known/mta-sts.txt',
      tlsRpt: 'mailto:smtp-report@aifreedomtrust.com',
    });
    validateManifest(dnsManifest);

    // 2. Start real loopback SMTP + Attachment server
    smtp = await startLoopbackSmtpReceiver();
    const recipient = 'fiam-acceptance-01@mail.aifreedomtrust.com';
    const sender = 'no-reply@mail.aifreedomtrust.com';
    const token = `v19-local-${randomBytes(24).toString('hex')}`;

    attSrv = await createAttachmentServer({
      dataDir: join(workDir, 'att-data'),
      credentials: [{
        token,
        principal: 'fiam:booksmith',
        allowedRecipients: [recipient],
      }],
      scanCommand: '/bin/true',
      transport: new SmtpLoopbackTransport({ host: '127.0.0.1', port: smtp.port, helo: 'mail.aifreedomtrust.com' }),
      defaultFrom: sender,
    });
    await new Promise((res) => attSrv.server.listen(0, '127.0.0.1', res));
    const attBaseUrl = `http://127.0.0.1:${attSrv.server.address().port}`;

    // 3. Deliver real Aetherion Second Genesis PDF & EPUB
    const artifacts = [
      {
        fileName: 'Aetherion_Second_Genesis.pdf',
        contentType: 'application/pdf',
        bytes: buildAetherionPdf(),
      },
      {
        fileName: 'Aetherion_Second_Genesis.epub',
        contentType: 'application/epub+zip',
        bytes: buildAetherionEpub(),
      },
    ];

    const deliveries = [];
    for (const [idx, art] of artifacts.entries()) {
      const filePath = join(workDir, art.fileName);
      await writeFile(filePath, art.bytes);
      const sourceSha256 = createHash('sha256').update(art.bytes).digest('hex');
      const pub = await publishPublication({
        filePath,
        expectedSha256: sourceSha256,
        recipient,
        identity: 'fiam:booksmith',
        idempotencyKey: `v19-aetherion-${idx + 1}`,
        attachmentBaseUrl: attBaseUrl,
        token,
        deliver: true,
        from: sender,
        subject: `Aetherion Second Genesis Native Mail Delivery: ${art.fileName}`,
      });
      if (pub.delivery?.status !== 'smtp_accepted') {
        throw new Error(`SMTP delivery failed for ${art.fileName}`);
      }

      const wireMsg = smtp.received.find((msg) => {
        const parsed = parseMultipartMime(msg.raw);
        return parsed.attachments.some((a) => a.fileName === art.fileName);
      });
      if (!wireMsg) throw new Error(`Wire SMTP message missing for ${art.fileName}`);
      const parsed = parseMultipartMime(wireMsg.raw);
      const att = parsed.attachments.find((a) => a.fileName === art.fileName);
      if (!att || att.sha256 !== sourceSha256 || !att.data.equals(art.bytes)) {
        throw new Error(`Byte-for-byte SHA-256 mismatch for ${art.fileName}`);
      }
      if (att.contentType !== art.contentType) {
        throw new Error(`Content-Type mismatch for ${art.fileName}`);
      }

      const retRes = await fetch(`${attBaseUrl}/v1/deliveries/${pub.delivery.deliveryId}/retrieval`, {
        method: 'POST',
        headers: { authorization: `Bearer ${token}`, 'content-type': 'application/json' },
        body: JSON.stringify({ retrievedSha256: att.sha256, mailboxUid: wireMsg.uid }),
      });
      if (!retRes.ok) throw new Error(`Retrieval confirmation failed: HTTP ${retRes.status}`);

      deliveries.push({
        fileName: art.fileName,
        contentType: att.contentType,
        bytes: att.size,
        sourceSha256,
        retrievedSha256: att.sha256,
        sha256Match: true,
        uploadReceiptId: pub.uploadReceipt.id,
        deliveryId: pub.delivery.deliveryId,
        mailboxUid: wireMsg.uid,
      });
    }

    // 4. Verify cryptographic audit chain
    const auditRows = (await readFile(join(workDir, 'att-data', 'audit.jsonl'), 'utf8'))
      .trim().split('\n').map((line) => JSON.parse(line));
    const anchor = JSON.parse(await readFile(join(workDir, 'att-data', 'audit.anchor.json'), 'utf8'));
    const verifiedHead = verifyAuditChain(auditRows, { anchor });

    // 5. Enforce mandatory <=600s Monolithic0de lease & sign real Ed25519 receipt
    const lease = createMonolithic0deLease({
      targetRepo: 'AIFreedomTrustFederation/VPS',
      headBranch: 'feat/federation-mail-unified-commissioning',
      expectedHeadCommit: commitSha,
      steward: 'steward:aift-commissioning',
      scope: 'federation.mail.local-isolated-verification',
      fencingToken: 1,
      ttlSeconds: MAX_LEASE_TTL_SECONDS,
    });
    const keys = generateSigningKeyPair({ custody: 'ephemeral-local-verification-key' });
    const signedReceipt = signCommissioningReceipt({
      expectedHeadCommit: commitSha,
      publicInternetDeliveryVerified: false,
      dnsManifestVerified: true,
      dnsChecks: dnsManifest.checks,
      deliveries,
      auditChain: { verified: true, seq: verifiedHead.seq, headHash: verifiedHead.hash },
      remainingFounderBlockers: [
        'authorized_public_mail_host_with_unblocked_ports_25_465_587_993_and_ptr',
        'cloudflare_dns_apply_with_live_dkim_and_unproxied_mail_host',
        'dedicated_fiam_service_inbox_and_protected_github_cloudflare_secrets',
        'independent_non_author_production_readback_acceptance',
      ],
    }, {
      lease,
      privateKeyPem: keys.privateKeyPem,
      publicKeyPem: keys.publicKeyPem,
      keyCustody: keys.keyCustody,
      acceptanceBoundary: 'LOCAL_ISOLATED_PRIVATE_COMMISSIONING_ONLY',
    });

    const verification = verifyCommissioningReceipt(signedReceipt, {
      expectedHeadCommit: commitSha,
      trustedPublicKeyPem: keys.publicKeyPem,
    });

    return { signedReceipt, verification };
  } finally {
    if (attSrv) await new Promise((res) => attSrv.server.close(res));
    if (smtp) await smtp.close();
    await rm(workDir, { recursive: true, force: true });
  }
}

if (import.meta.url === `file://${process.argv[1]}`) {
  runUnifiedLocalCommissioning()
    .then((result) => {
      console.log(JSON.stringify(result, null, 2));
    })
    .catch((err) => {
      console.error(err);
      process.exit(1);
    });
}

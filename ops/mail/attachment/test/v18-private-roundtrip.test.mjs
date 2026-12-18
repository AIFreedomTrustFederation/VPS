// V18 Private Mail Commissioning — rootless isolated real SMTP round trip
// for PDF and EPUB delivery between Federation mailboxes, verifying MIME
// structure, byte-for-byte SHA-256 attachment integrity, and audit-chain continuity.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { createServer as createTcpServer } from 'node:net';
import { mkdtemp, readFile, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { createHash } from 'node:crypto';
import { createAttachmentServer, verifyAuditChain } from '../src/server.mjs';
import { SmtpLoopbackTransport } from '../src/transport.mjs';
import { parseMultipartMime } from '../src/mime.mjs';
import { publishPublication } from '../../booksmith/publish.mjs';

const CRC_TABLE = (() => {
  const table = new Uint32Array(256);
  for (let n = 0; n < 256; n += 1) {
    let c = n;
    for (let k = 0; k < 8; k += 1) c = c & 1 ? 0xedb88320 ^ (c >>> 1) : c >>> 1;
    table[n] = c >>> 0;
  }
  return table;
})();

function crc32(buf) {
  let c = 0xffffffff;
  for (const byte of buf) c = CRC_TABLE[(c ^ byte) & 0xff] ^ (c >>> 8);
  return (c ^ 0xffffffff) >>> 0;
}

function buildValidEpub(title = 'Aetherion Private Commissioning') {
  const entries = [
    { name: 'mimetype', data: Buffer.from('application/epub+zip') },
    { name: 'META-INF/container.xml', data: Buffer.from('<?xml version="1.0"?><container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles></container>') },
    { name: 'OEBPS/content.opf', data: Buffer.from(`<?xml version="1.0"?><package version="3.0"><metadata><dc:title>${title}</dc:title></metadata></package>`) },
    { name: 'OEBPS/ch1.xhtml', data: Buffer.from('<html><body><h1>Chapter 1</h1><p>Federation Mail V18 EPUB payload.</p></body></html>') },
  ];
  const locals = [];
  const centrals = [];
  let offset = 0;
  for (const entry of entries) {
    const nameBuf = Buffer.from(entry.name, 'utf8');
    const local = Buffer.alloc(30);
    local.write('PK\x03\x04', 0, 'latin1');
    local.writeUInt16LE(20, 4);
    local.writeUInt32LE(crc32(entry.data), 14);
    local.writeUInt32LE(entry.data.length, 18);
    local.writeUInt32LE(entry.data.length, 22);
    local.writeUInt16LE(nameBuf.length, 26);
    const localChunk = Buffer.concat([local, nameBuf, entry.data]);

    const central = Buffer.alloc(46);
    central.write('PK\x01\x02', 0, 'latin1');
    central.writeUInt16LE(20, 4);
    central.writeUInt16LE(20, 6);
    central.writeUInt32LE(crc32(entry.data), 16);
    central.writeUInt32LE(entry.data.length, 20);
    central.writeUInt32LE(entry.data.length, 24);
    central.writeUInt16LE(nameBuf.length, 28);
    central.writeUInt32LE(offset, 42);
    locals.push(localChunk);
    centrals.push(Buffer.concat([central, nameBuf]));
    offset += localChunk.length;
  }
  const centralBuf = Buffer.concat(centrals);
  const eocd = Buffer.alloc(22);
  eocd.write('PK\x05\x06', 0, 'latin1');
  eocd.writeUInt16LE(entries.length, 8);
  eocd.writeUInt16LE(entries.length, 10);
  eocd.writeUInt32LE(centralBuf.length, 12);
  eocd.writeUInt32LE(offset, 16);
  return Buffer.concat([...locals, centralBuf, eocd]);
}

function buildValidPdf(note = 'Federation Mail V18 PDF payload') {
  return Buffer.from([
    '%PDF-1.4',
    '1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj',
    '2 0 obj<</Type/Pages/Count 1/Kids[3 0 R]>>endobj',
    `3 0 obj<</Type/Page/Parent 2 0 R/MediaBox[0 0 612 792]>>endobj % ${note}`,
    'trailer<</Root 1 0 R>>',
    '%%EOF',
    '',
  ].join('\n'));
}

// Minimal rootless loopback SMTP sink that stores received raw RFC 5322 messages
// per recipient mailbox (with RFC 5321 dot-unstuffing).
function startLoopbackSmtpMailbox() {
  const mailboxes = new Map();
  const server = createTcpServer((socket) => {
    let state = 'CMD';
    let mailFrom = '';
    let rcptTo = [];
    let dataBuf = '';
    let lineBuf = '';
    socket.write('220 localhost ESMTP AIFT-Private-Loopback\r\n');
    socket.on('data', (chunk) => {
      const text = chunk.toString('latin1');
      if (state === 'DATA') {
        dataBuf += text;
        const endIdx = dataBuf.indexOf('\r\n.\r\n');
        if (endIdx >= 0) {
          const rawMessage = dataBuf.slice(0, endIdx).replace(/\r\n\.\./g, '\r\n.');
          for (const rcpt of rcptTo) {
            const box = mailboxes.get(rcpt) || [];
            box.push({ uid: String(box.length + 1), mailFrom, rcptTo: rcpt, raw: Buffer.from(rawMessage, 'latin1') });
            mailboxes.set(rcpt, box);
          }
          dataBuf = dataBuf.slice(endIdx + 5);
          state = 'CMD';
          mailFrom = '';
          rcptTo = [];
          socket.write('250 2.0.0 OK queued in local Federation mailbox\r\n');
          lineBuf = dataBuf;
          dataBuf = '';
        } else {
          return;
        }
      } else {
        lineBuf += text;
      }
      while (state === 'CMD') {
        const idx = lineBuf.indexOf('\r\n');
        if (idx < 0) break;
        const line = lineBuf.slice(0, idx);
        lineBuf = lineBuf.slice(idx + 2);
        const upper = line.toUpperCase();
        if (upper.startsWith('EHLO') || upper.startsWith('HELO')) {
          socket.write('250-localhost\r\n250 8BITMIME\r\n');
        } else if (upper.startsWith('MAIL FROM:')) {
          mailFrom = line.slice(10).trim().replace(/^<|>$/g, '');
          socket.write('250 2.1.0 OK\r\n');
        } else if (upper.startsWith('RCPT TO:')) {
          rcptTo.push(line.slice(8).trim().replace(/^<|>$/g, '').toLowerCase());
          socket.write('250 2.1.5 OK\r\n');
        } else if (upper === 'DATA') {
          state = 'DATA';
          dataBuf = lineBuf;
          lineBuf = '';
          socket.write('354 Start mail input; end with <CRLF>.<CRLF>\r\n');
        } else if (upper === 'QUIT') {
          socket.write('221 2.0.0 Bye\r\n');
          socket.end();
        } else {
          socket.write('500 5.5.1 Unknown command\r\n');
        }
      }
    });
  });
  return { server, mailboxes };
}

test('V18: private PDF and EPUB Booksmith delivery round trip preserves exact SHA-256 and audit chain', async (t) => {
  const workDir = await mkdtemp(join(tmpdir(), 'aift-v18-rt-'));
  t.after(() => rm(workDir, { recursive: true, force: true }));

  const smtp = startLoopbackSmtpMailbox();
  await new Promise((resolve) => smtp.server.listen(0, '127.0.0.1', resolve));
  t.after(() => new Promise((resolve) => smtp.server.close(resolve)));
  const smtpPort = smtp.server.address().port;

  const token = 'v18-booksmith-token-' + 'v'.repeat(32);
  const srv = await createAttachmentServer({
    dataDir: join(workDir, 'data'),
    credentials: [{
      token,
      principal: 'fiam:booksmith',
      allowedRecipients: ['reader@mail.aifreedomtrust.com'],
    }],
    scanCommand: '/bin/true',
    transport: new SmtpLoopbackTransport({ host: '127.0.0.1', port: smtpPort, helo: 'localhost' }),
    defaultFrom: 'booksmith@mail.aifreedomtrust.com',
  });
  await new Promise((resolve) => srv.server.listen(0, '127.0.0.1', resolve));
  t.after(() => new Promise((resolve) => srv.server.close(resolve)));
  const baseUrl = `http://127.0.0.1:${srv.server.address().port}`;

  const artifacts = [
    { fileName: 'aetherion-v18.pdf', contentType: 'application/pdf', bytes: buildValidPdf('Aetherion V18') },
    { fileName: 'aetherion-v18.epub', contentType: 'application/epub+zip', bytes: buildValidEpub('Aetherion V18') },
  ];

  for (const [idx, art] of artifacts.entries()) {
    const filePath = join(workDir, art.fileName);
    await writeFile(filePath, art.bytes);
    const expectedSha = createHash('sha256').update(art.bytes).digest('hex');

    const pub = await publishPublication({
      filePath,
      expectedSha256: expectedSha,
      recipient: 'reader@mail.aifreedomtrust.com',
      identity: 'fiam:booksmith',
      idempotencyKey: `v18-private-pub-${idx + 1}`,
      attachmentBaseUrl: baseUrl,
      token,
      deliver: true,
      from: 'booksmith@mail.aifreedomtrust.com',
    });

    assert.equal(pub.uploadReceipt.status, 'accepted');
    assert.equal(pub.delivery.status, 'smtp_accepted');
    assert.equal(pub.sent, true);
    assert.equal(pub.retrieval.status, 'unverified');

    const inbox = smtp.mailboxes.get('reader@mail.aifreedomtrust.com') || [];
    assert.equal(inbox.length, idx + 1);
    const msg = inbox[idx];
    const parsed = parseMultipartMime(msg.raw);
    assert.match(parsed.contentType, /^multipart\/mixed/i);
    assert.equal(parsed.attachments.length, 1);
    assert.equal(parsed.attachments[0].fileName, art.fileName);
    assert.equal(parsed.attachments[0].contentType, art.contentType);
    assert.equal(parsed.attachments[0].sha256, expectedSha);
    assert.equal(parsed.attachments[0].data.equals(art.bytes), true);

    // Record verified recipient retrieval
    const ret = await fetch(`${baseUrl}/v1/deliveries/${pub.delivery.deliveryId}/retrieval`, {
      method: 'POST',
      headers: { authorization: `Bearer ${token}`, 'content-type': 'application/json' },
      body: JSON.stringify({ retrievedSha256: parsed.attachments[0].sha256, mailboxUid: msg.uid }),
    });
    assert.equal(ret.status, 200);
    const retBody = await ret.json();
    assert.equal(retBody.retrieval.status, 'retrieved');
    assert.equal(retBody.retrieval.retrievedSha256, expectedSha);
  }

  // Verify full audit chain on disk
  const auditRows = (await readFile(join(workDir, 'data', 'audit.jsonl'), 'utf8')).trim().split('\n').map((l) => JSON.parse(l));
  const anchor = JSON.parse(await readFile(join(workDir, 'data', 'audit.anchor.json'), 'utf8'));
  const verified = verifyAuditChain(auditRows, { anchor });
  assert.equal(verified.seq, 8); // 2 x (accepted + delivery_queued + delivery_accepted + delivery_retrieved)
});

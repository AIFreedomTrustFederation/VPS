#!/usr/bin/env node
// AIFT V18 — Rootless isolated private Federation Mail commissioning harness.
// Executes real PDF and EPUB MIME delivery through:
//   Booksmith publishPublication -> Attachment Server (FIAM principal + scanner + audit chain)
//   -> SmtpLoopbackTransport -> Real isolated Mox (localserve) SMTP -> Real Mox IMAPS TLS mailbox
// Verifies byte-for-byte SHA-256 attachment integrity on retrieval and audit-chain continuity.
// Scope: LOCAL_ISOLATED_PRIVATE_COMMISSIONING_ONLY (never claims public SMTP or external delivery).
import { createHash, randomBytes } from 'node:crypto';
import { mkdtemp, readFile, rm, writeFile } from 'node:fs/promises';
import { createServer as createTcpServer } from 'node:net';
import { connect as connectTls } from 'node:tls';
import { tmpdir } from 'node:os';
import { join, resolve } from 'node:path';
import { execFile, spawn } from 'node:child_process';
import { promisify } from 'node:util';
import { createAttachmentServer, verifyAuditChain } from '../attachment/src/server.mjs';
import { SmtpLoopbackTransport } from '../attachment/src/transport.mjs';
import { parseMultipartMime } from '../attachment/src/mime.mjs';
import { publishPublication } from '../booksmith/publish.mjs';

const execFileAsync = promisify(execFile);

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

function buildValidPdf(note) {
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

function buildValidEpub(title) {
  const entries = [
    { name: 'mimetype', data: Buffer.from('application/epub+zip') },
    { name: 'META-INF/container.xml', data: Buffer.from('<?xml version="1.0"?><container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles></container>') },
    { name: 'OEBPS/content.opf', data: Buffer.from(`<?xml version="1.0"?><package version="3.0"><metadata><dc:title>${title}</dc:title></metadata></package>`) },
    { name: 'OEBPS/chapter1.xhtml', data: Buffer.from('<html><body><h1>Aetherion</h1><p>V18 private Mox IMAPS commissioning.</p></body></html>') },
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

async function freePort() {
  const srv = createTcpServer();
  await new Promise((res, rej) => { srv.once('error', rej); srv.listen(0, '127.0.0.1', res); });
  const { port } = srv.address();
  await new Promise((res) => srv.close(res));
  return port;
}

async function waitPort(port, timeoutMs = 30000) {
  const end = Date.now() + timeoutMs;
  while (Date.now() < end) {
    try {
      await new Promise((res, rej) => {
        const s = createTcpServer();
        s.close();
        import('node:net').then(({ createConnection }) => {
          const c = createConnection({ host: '127.0.0.1', port });
          c.once('connect', () => { c.destroy(); res(); });
          c.once('error', (e) => { c.destroy(); rej(e); });
        });
      });
      return;
    } catch {
      await new Promise((r) => setTimeout(r, 250));
    }
  }
  throw new Error(`timeout waiting for port ${port}`);
}

// Minimal IMAPS TLS client (strict CA verification against Mox's localhost.crt)
// that logs in, selects INBOX, searches all UIDs, and fetches raw RFC822 messages.
async function fetchImapsInbox({ port, caCert, user, password }) {
  return new Promise((resolvePromise, rejectPromise) => {
    const sock = connectTls({
      host: 'localhost',
      port,
      ca: caCert,
      servername: 'localhost',
      minVersion: 'TLSv1.2',
      rejectUnauthorized: true,
    });
    let buf = Buffer.alloc(0);
    let tagSeq = 0;
    let waiter = null;

    const fail = (err) => { sock.destroy(); rejectPromise(err); };
    sock.on('error', fail);

    function checkWaiter() {
      if (!waiter) return;
      const text = buf.toString('latin1');
      if (waiter.kind === 'greeting') {
        const nl = text.indexOf('\r\n');
        if (nl >= 0) {
          const line = text.slice(0, nl);
          buf = buf.subarray(nl + 2);
          const w = waiter; waiter = null;
          w.resolve(line);
        }
        return;
      }
      const marker = `\r\n${waiter.tag} `;
      let idx = text.startsWith(`${waiter.tag} `) ? 0 : text.indexOf(marker);
      if (idx >= 0) {
        const lineStart = idx === 0 ? 0 : idx + 2;
        const lineEnd = text.indexOf('\r\n', lineStart);
        if (lineEnd >= 0) {
          const resp = buf.subarray(0, lineEnd + 2);
          buf = buf.subarray(lineEnd + 2);
          const w = waiter; waiter = null;
          w.resolve(resp);
        }
      }
    }

    sock.on('data', (chunk) => {
      buf = Buffer.concat([buf, chunk]);
      checkWaiter();
    });

    const sendCmd = (cmd) => new Promise((res) => {
      tagSeq += 1;
      const tag = `A${String(tagSeq).padStart(3, '0')}`;
      waiter = { kind: 'cmd', tag, resolve: res };
      sock.write(`${tag} ${cmd}\r\n`, 'latin1');
      checkWaiter();
    });

    sock.once('secureConnect', async () => {
      try {
        const tlsProtocol = sock.getProtocol();
        const greeting = await new Promise((res) => { waiter = { kind: 'greeting', resolve: res }; checkWaiter(); });
        if (!greeting.startsWith('* OK')) throw new Error(`imaps_bad_greeting: ${greeting}`);

        const loginResp = (await sendCmd(`LOGIN "${user}" "${password}"`)).toString('latin1');
        if (!/A\d+ OK/i.test(loginResp)) throw new Error(`imaps_login_failed: ${loginResp}`);

        const selResp = (await sendCmd('SELECT INBOX')).toString('latin1');
        if (!/A\d+ OK/i.test(selResp)) throw new Error(`imaps_select_failed: ${selResp}`);

        const searchResp = (await sendCmd('UID SEARCH ALL')).toString('latin1');
        const m = /\* SEARCH([0-9 ]*)/.exec(searchResp);
        const uids = m ? m[1].trim().split(/\s+/).filter(Boolean) : [];

        const messages = [];
        for (const uid of uids) {
          const fetchBuf = await sendCmd(`UID FETCH ${uid} (RFC822)`);
          const fetchText = fetchBuf.toString('latin1');
          const litMatch = /RFC822 \{(\d+)\}\r\n/.exec(fetchText);
          if (!litMatch) throw new Error(`imaps_literal_missing for uid ${uid}`);
          const byteLen = Number(litMatch[1]);
          const dataStart = litMatch.index + litMatch[0].length;
          const raw = fetchBuf.subarray(dataStart, dataStart + byteLen);
          messages.push({ uid, raw });
        }
        await sendCmd('LOGOUT');
        sock.end();
        resolvePromise({ tlsProtocol, messages });
      } catch (err) {
        fail(err);
      }
    });
  });
}

async function main() {
  const moxBin = process.env.AIFT_MOX_BIN;
  if (!moxBin) {
    console.error('AIFT_MOX_BIN must point to an executable mox binary');
    process.exit(2);
  }
  const repoRoot = resolve(process.env.AIFT_QA_REPO || process.cwd());
  const templatePath = join(repoRoot, 'ops/mail/termux/mox/domains.loopback.conf.template');
  const workDir = await mkdtemp(join(tmpdir(), 'aift-v18-mox-'));
  const cfgDir = join(workDir, 'instance');
  let moxProc = null;
  let attSrv = null;

  const receipt = {
    schema: 'aift.mail.v18-private-commissioning.v1',
    scope: 'LOCAL_ISOLATED_PRIVATE_COMMISSIONING_ONLY',
    startedAt: new Date().toISOString(),
    publicSmtpTested: false,
    productionCommissioned: false,
    externalDeliveryClaimed: false,
    deliveries: [],
    auditChain: null,
    result: 'FAIL',
  };

  try {
    const moxVer = (await execFileAsync(moxBin, ['version'])).stdout.trim().replace(/\n/g, ' ');
    receipt.moxVersion = moxVer;

    // 1. Initialize isolated Mox instance
    await execFileAsync(moxBin, ['localserve', '-initonly', '-ip', '127.0.0.1', '-dir', cfgDir], { cwd: workDir });
    const staticPath = join(cfgDir, 'mox.conf');
    let staticConf = await readFile(staticPath, 'utf8');
    const portMatches = [...new Set([...staticConf.matchAll(/^\t+Port:[ \t]*(\d+)[ \t]*$/gm)].map((m) => Number(m[1])).filter((p) => p > 0))];
    const ports = {};
    for (const oldPort of portMatches) ports[oldPort] = await freePort();
    ports.relay = await freePort();
    ports.sink = await freePort();

    staticConf = staticConf.replace(/^(\t+Port:[ \t]*)(\d+)[ \t]*$/gm, (_, prefix, p) => `${prefix}${ports[Number(p)] ?? p}`);
    await writeFile(staticPath, staticConf, 'utf8');

    let domainsConf = await readFile(templatePath, 'utf8');
    domainsConf = domainsConf
      .replaceAll('{{RELAY_PORT}}', String(ports.relay))
      .replaceAll('{{SINK_PORT}}', String(ports.sink))
      .replaceAll('{{WEBHOOK_TOKEN}}', randomBytes(32).toString('hex'))
      .replaceAll('{{INCOMING_TOKEN}}', randomBytes(32).toString('hex'));
    await writeFile(join(cfgDir, 'domains.conf'), domainsConf, 'utf8');
    await execFileAsync(moxBin, ['-config', staticPath, 'config', 'test'], { cwd: workDir });

    // 2. Start isolated Mox
    moxProc = spawn(moxBin, ['-loglevel', 'error', 'localserve', '-dir', cfgDir], {
      cwd: workDir,
      stdio: 'ignore',
      detached: true,
    });
    await waitPort(ports[1993]);
    await waitPort(ports[1025]);

    const fiamPassword = randomBytes(24).toString('hex');
    const setPw = async (account, pw) => {
      await new Promise((res, rej) => {
        const child = spawn(moxBin, ['-config', staticPath, 'setaccountpassword', account], { cwd: workDir });
        child.stdin.write(`${pw}\n`);
        child.stdin.end();
        child.on('close', (code) => (code === 0 ? res() : rej(new Error(`setaccountpassword ${account} exit ${code}`))));
      });
    };
    await setPw('fiam-acceptance', fiamPassword);
    await setPw('no-reply', randomBytes(24).toString('hex'));

    // 3. Start real Attachment Server wired to Mox's real SMTP port
    const recipient = 'fiam-acceptance-01@mail.aifreedomtrust.com';
    const sender = 'mox@localhost';
    const token = `v18-mox-token-${randomBytes(24).toString('hex')}`;
    attSrv = await createAttachmentServer({
      dataDir: join(workDir, 'att-data'),
      credentials: [{
        token,
        principal: 'fiam:booksmith',
        allowedRecipients: [recipient],
      }],
      scanCommand: '/bin/true',
      transport: new SmtpLoopbackTransport({ host: '127.0.0.1', port: ports[1025], helo: 'localhost' }),
      defaultFrom: sender,
    });
    await new Promise((res) => attSrv.server.listen(0, '127.0.0.1', res));
    const attBaseUrl = `http://127.0.0.1:${attSrv.server.address().port}`;

    // 4. Publish real PDF and real EPUB via Booksmith
    const artifacts = [
      { fileName: 'aetherion-v18-private.pdf', contentType: 'application/pdf', bytes: buildValidPdf('V18 Mox IMAPS PDF') },
      { fileName: 'aetherion-v18-private.epub', contentType: 'application/epub+zip', bytes: buildValidEpub('Aetherion V18 Private Edition') },
    ];
    const published = [];
    for (const [idx, art] of artifacts.entries()) {
      const filePath = join(workDir, art.fileName);
      await writeFile(filePath, art.bytes);
      const expectedSha256 = createHash('sha256').update(art.bytes).digest('hex');
      const pub = await publishPublication({
        filePath,
        expectedSha256,
        recipient,
        identity: 'fiam:booksmith',
        idempotencyKey: `v18-mox-pub-${idx + 1}`,
        attachmentBaseUrl: attBaseUrl,
        token,
        deliver: true,
        from: sender,
        subject: `AIFT V18 Private Commissioning: ${art.fileName}`,
      });
      if (pub.delivery?.status !== 'smtp_accepted') {
        throw new Error(`SMTP acceptance failed for ${art.fileName}: ${JSON.stringify(pub.delivery)}`);
      }
      published.push({ art, expectedSha256, pub });
    }

    // 5. Retrieve delivered messages over real IMAPS TLS and verify byte-for-byte SHA-256
    const caCert = await readFile(join(cfgDir, 'localhost.crt'));
    let inbox = { tlsProtocol: null, messages: [] };
    const deadline = Date.now() + 15000;
    while (Date.now() < deadline) {
      inbox = await fetchImapsInbox({ port: ports[1993], caCert, user: recipient, password: fiamPassword });
      if (inbox.messages.length >= artifacts.length) break;
      await new Promise((r) => setTimeout(r, 400));
    }
    if (inbox.messages.length < artifacts.length) {
      throw new Error(`Expected ${artifacts.length} messages in IMAPS INBOX, found ${inbox.messages.length}`);
    }
    receipt.imapsTlsProtocol = inbox.tlsProtocol;

    const parsedInbox = inbox.messages.map((m) => ({ uid: m.uid, parsed: parseMultipartMime(m.raw) }));
    for (const item of published) {
      const match = parsedInbox.find((entry) => entry.parsed.attachments.some((a) => a.fileName === item.art.fileName));
      if (!match) throw new Error(`Attachment ${item.art.fileName} not found in IMAPS INBOX`);
      const att = match.parsed.attachments.find((a) => a.fileName === item.art.fileName);
      if (att.sha256 !== item.expectedSha256 || !att.data.equals(item.art.bytes)) {
        throw new Error(`SHA-256 mismatch for ${item.art.fileName}: expected ${item.expectedSha256}, got ${att.sha256}`);
      }
      if (att.contentType !== item.art.contentType) {
        throw new Error(`Content-Type mismatch for ${item.art.fileName}: expected ${item.art.contentType}, got ${att.contentType}`);
      }
      const retRes = await fetch(`${attBaseUrl}/v1/deliveries/${item.pub.delivery.deliveryId}/retrieval`, {
        method: 'POST',
        headers: { authorization: `Bearer ${token}`, 'content-type': 'application/json' },
        body: JSON.stringify({ retrievedSha256: att.sha256, mailboxUid: match.uid }),
      });
      if (!retRes.ok) throw new Error(`Retrieval confirmation failed: HTTP ${retRes.status}`);
      receipt.deliveries.push({
        fileName: item.art.fileName,
        contentType: att.contentType,
        bytes: att.size,
        sourceSha256: item.expectedSha256,
        retrievedSha256: att.sha256,
        sha256Match: true,
        uploadReceiptId: item.pub.uploadReceipt.id,
        deliveryId: item.pub.delivery.deliveryId,
        smtpCode: item.pub.delivery.transportResult?.smtpCode ?? null,
        mailboxUid: match.uid,
        mimeContentType: match.parsed.contentType,
      });
    }

    // 6. Verify audit-chain continuity on disk
    const auditRows = (await readFile(join(workDir, 'att-data', 'audit.jsonl'), 'utf8')).trim().split('\n').map((l) => JSON.parse(l));
    const anchor = JSON.parse(await readFile(join(workDir, 'att-data', 'audit.anchor.json'), 'utf8'));
    const verifiedHead = verifyAuditChain(auditRows, { anchor });
    receipt.auditChain = { verified: true, seq: verifiedHead.seq, headHash: verifiedHead.hash };
    receipt.result = 'PASS';
    receipt.finishedAt = new Date().toISOString();
    console.log(JSON.stringify(receipt, null, 2));
  } finally {
    if (attSrv) await new Promise((res) => attSrv.server.close(res));
    if (moxProc && moxProc.pid) {
      try { process.kill(-moxProc.pid, 'SIGTERM'); } catch { /* ignore */ }
      await new Promise((r) => setTimeout(r, 300));
      try { process.kill(-moxProc.pid, 'SIGKILL'); } catch { /* ignore */ }
    }
    await rm(workDir, { recursive: true, force: true });
  }
}

main().catch((err) => {
  console.error(err);
  process.exit(1);
});

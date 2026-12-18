import { test } from 'node:test';
import assert from 'node:assert/strict';
import { mkdtemp, readFile, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { deflateRawSync, gzipSync } from 'node:zlib';
import { createHash } from 'node:crypto';
import { createAttachmentServer } from '../src/server.mjs';
import { DEFAULT_LIMITS } from '../src/validate.mjs';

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

function zipEntry(name, data, method = 0, compressed = data, localOffset = 0) {
  const nameBuf = Buffer.from(name, 'utf8');
  const local = Buffer.alloc(30);
  local.write('PK\x03\x04', 0, 'latin1');
  local.writeUInt16LE(20, 4);
  local.writeUInt16LE(0, 6);
  local.writeUInt16LE(method, 8);
  local.writeUInt16LE(0, 10);
  local.writeUInt16LE(0, 12);
  local.writeUInt32LE(crc32(data), 14);
  local.writeUInt32LE(compressed.length, 18);
  local.writeUInt32LE(data.length, 22);
  local.writeUInt16LE(nameBuf.length, 26);
  local.writeUInt16LE(0, 28);
  const central = Buffer.alloc(46);
  central.write('PK\x01\x02', 0, 'latin1');
  central.writeUInt16LE(20, 4);
  central.writeUInt16LE(20, 6);
  central.writeUInt16LE(0, 8);
  central.writeUInt16LE(method, 10);
  central.writeUInt16LE(0, 12);
  central.writeUInt16LE(0, 14);
  central.writeUInt32LE(crc32(data), 16);
  central.writeUInt32LE(compressed.length, 20);
  central.writeUInt32LE(data.length, 24);
  central.writeUInt16LE(nameBuf.length, 28);
  central.writeUInt16LE(0, 30);
  central.writeUInt16LE(0, 32);
  central.writeUInt16LE(0, 34);
  central.writeUInt16LE(0, 36);
  central.writeUInt32LE(0, 38);
  central.writeUInt32LE(localOffset, 42);
  return { local: Buffer.concat([local, nameBuf, compressed]), central: Buffer.concat([central, nameBuf]) };
}

function makeZip(entries) {
  const locals = [];
  const centrals = [];
  let offset = 0;
  for (const entry of entries) {
    const built = zipEntry(entry.name, entry.data, entry.method || 0, entry.compressed || entry.data, offset);
    locals.push(built.local);
    centrals.push(built.central);
    offset += built.local.length;
  }
  const centralBuf = Buffer.concat(centrals);
  const eocd = Buffer.alloc(22);
  eocd.write('PK\x05\x06', 0, 'latin1');
  eocd.writeUInt16LE(0, 4);
  eocd.writeUInt16LE(0, 6);
  eocd.writeUInt16LE(entries.length, 8);
  eocd.writeUInt16LE(entries.length, 10);
  eocd.writeUInt32LE(centralBuf.length, 12);
  eocd.writeUInt32LE(locals.reduce((sum, part) => sum + part.length, 0), 16);
  eocd.writeUInt16LE(0, 20);
  return Buffer.concat([...locals, centralBuf, eocd]);
}

function makeTar(entries) {
  const blocks = [];
  let offset = 0;
  for (const entry of entries) {
    const name = Buffer.from(entry.name.padEnd(100, '\0'), 'utf8');
    const size = entry.data.length;
    const header = Buffer.alloc(512);
    name.copy(header, 0);
    header.write(entry.mode || '0000644', 100, 8, 'ascii');
    header.write('0000000', 108, 8, 'ascii');
    header.write('0000000', 116, 8, 'ascii');
    header.write(size.toString(8).padStart(11, '0'), 124, 12, 'ascii');
    header.write('        ', 136, 8, 'ascii');
    header.write('0', 148, 1, 'ascii');
    header.write(entry.type || '0', 156, 1, 'ascii');
    let sum = 0;
    for (const byte of header) sum += byte;
    header.write(sum.toString(8).padStart(6, '0') + '\0 ', 148, 8, 'ascii');
    blocks.push(header);
    const data = Buffer.from(entry.data);
    blocks.push(data);
    const padded = Buffer.alloc(Math.ceil(data.length / 512) * 512);
    data.copy(padded, 0);
    blocks.push(padded);
    offset += data.length;
  }
  blocks.push(Buffer.alloc(1024));
  return Buffer.concat(blocks);
}

function pdf(content = 'hello') {
  return Buffer.from(`%PDF-1.4\n1 0 obj<</Type/Catalog>>endobj\ntrailer<<>>\n%%EOF\n${content}\n`);
}

async function startServer(overrides = {}) {
  const dataDir = await mkdtemp(join(tmpdir(), 'aift-att-'));
  const tokenFile = join(dataDir, 'token');
  await writeFile(tokenFile, `test-token-${'x'.repeat(40)}`, { mode: 0o600 });
  const server = await createAttachmentServer({
    dataDir,
    tokenFile,
    principal: overrides.principal ?? 'agent:test',
    allowedRecipients: new Set(['recipient@example.com']),
    allowUnscanned: false,
    scanCommand: overrides.scanCommand ?? '/bin/true',
    limits: {
      ...DEFAULT_LIMITS,
      maxAttachmentBytes: 2 * 1024 * 1024,
      maxRatePerIdentity: 20,
      ...overrides.limits,
    },
    allowUnscanned: overrides.allowUnscanned ?? false,
  });
  await new Promise((resolve) => server.server.listen(0, '127.0.0.1', resolve));
  const base = `http://127.0.0.1:${server.server.address().port}`;
  return {
    base,
    dataDir,
    async post(body, token = 'test-token-' + 'x'.repeat(40), identity = 'agent:test') {
      const res = await fetch(`${base}/v1/attachments`, {
        method: 'POST',
        headers: {
          authorization: `Bearer ${token}`,
          'content-type': 'application/json',
          'x-aift-identity': identity,
        },
        body: JSON.stringify(body),
      });
      return { status: res.status, body: await res.json() };
    },
    async close() {
      await new Promise((resolve) => server.server.close(resolve));
      await rm(dataDir, { recursive: true, force: true });
    },
  };
}

function body({ data, fileName, contentType, key = 'key-' + Math.random().toString(16).slice(2), recipient = 'recipient@example.com', sha256, size }) {
  return {
    idempotencyKey: key,
    recipient,
    fileName,
    contentType,
    size: size ?? data.length,
    sha256: sha256 ?? createHash('sha256').update(data).digest('hex'),
    data: data.toString('base64'),
  };
}

test('accepts PDF, EPUB, Markdown, ZIP and tar.gz and writes content-addressed blobs', async (t) => {
  const h = await startServer();
  t.after(() => h.close());

  const epub = makeZip([
    { name: 'mimetype', data: Buffer.from('application/epub+zip'), method: 0 },
    { name: 'META-INF/container.xml', data: Buffer.from('<container/>') },
    { name: 'OEBPS/content.opf', data: Buffer.from('<opf/>') },
  ]);
  const tar = makeTar([{ name: 'hello.txt', data: Buffer.from('hello') }]);
  const tarGz = gzipSync(tar);

  const cases = [
    { data: pdf(), fileName: 'paper.pdf', contentType: 'application/pdf' },
    { data: epub, fileName: 'book.epub', contentType: 'application/epub+zip' },
    { data: Buffer.from('# Hello\n'), fileName: 'note.md', contentType: 'text/markdown' },
    { data: makeZip([{ name: 'hello.txt', data: Buffer.from('hello') }]), fileName: 'bundle.zip', contentType: 'application/zip' },
    { data: tarGz, fileName: 'archive.tar.gz', contentType: 'application/gzip' },
  ];

  for (const [index, item] of cases.entries()) {
    const result = await h.post(body({ ...item, key: `accept-key-${index}` }));
    assert.equal(result.status, 201, JSON.stringify(result.body));
    assert.equal(result.body.status, 'accepted');
    assert.equal(result.body.fileName, item.fileName);
    assert.equal(result.body.scan, 'clean');
    assert.match(result.body.id, /^[0-9a-f]{64}$/);
  }

  const audit = await readFile(join(h.dataDir, 'audit.jsonl'), 'utf8');
  const rows = audit.trim().split('\n').map((line) => JSON.parse(line));
  assert.equal(rows.length, cases.length);
  assert.equal(rows[0].prev, '0'.repeat(64));
  for (const row of rows) {
    const { hash, ...body } = row;
    assert.equal(createHash('sha256').update(`${row.prev}\n${JSON.stringify(body)}`).digest('hex'), hash);
    assert.equal(body.decision, 'accepted');
    assert.ok(!('data' in body));
  }
});

test('sanitizes path traversal but rejects unsafe filenames', async (t) => {
  const h = await startServer();
  t.after(() => h.close());

  const accepted = await h.post(body({ data: pdf(), fileName: '../../etc/passwd.pdf', contentType: 'application/pdf', key: 'sanitize-key-1' }));
  assert.equal(accepted.status, 201);
  assert.equal(accepted.body.fileName, 'passwd.pdf');

  const rejected = await h.post(body({ data: pdf(), fileName: '..', contentType: 'application/pdf', key: 'sanitize-key-2' }));
  assert.equal(rejected.status, 422);
  assert.equal(rejected.body.error, 'filename_path');
});

test('rejects size, MIME/signature, SSRF and unsupported fields', async (t) => {
  const h = await startServer();
  t.after(() => h.close());

  const wrongMagic = await h.post(body({ data: Buffer.from('not a pdf'), fileName: 'fake.pdf', contentType: 'application/pdf', key: 'bad-key-1' }));
  assert.equal(wrongMagic.status, 422);
  assert.equal(wrongMagic.body.error, 'pdf_signature_invalid');

  const wrongMime = await h.post(body({ data: pdf(), fileName: 'paper.pdf', contentType: 'text/plain', key: 'bad-key-2' }));
  assert.equal(wrongMime.status, 422);
  assert.equal(wrongMime.body.error, 'mime_extension_mismatch');

  const ssrf = await h.post({ ...body({ data: pdf(), fileName: 'paper.pdf', contentType: 'application/pdf', key: 'bad-key-3' }), url: 'http://169.254.169.254/' });
  assert.equal(ssrf.status, 422);
  assert.equal(ssrf.body.error, 'ssrf_forbidden');

  const unknown = await h.post({ ...body({ data: pdf(), fileName: 'paper.pdf', contentType: 'application/pdf', key: 'bad-key-4' }), extra: 1 });
  assert.equal(unknown.status, 400);
  assert.equal(unknown.body.error, 'unexpected_field');
});

test('enforces attachment size limit', async (t) => {
  const h = await startServer({ limits: { maxAttachmentBytes: 1024 } });
  t.after(() => h.close());
  const result = await h.post(body({ data: pdf('x'.repeat(2048)), fileName: 'big.pdf', contentType: 'application/pdf', key: 'big-key-1' }));
  assert.equal(result.status, 413);
  assert.equal(result.body.error, 'attachment_too_large');
});

test('idempotent replay returns the same receipt and rejects key reuse with different content', async (t) => {
  const h = await startServer();
  t.after(() => h.close());
  const first = await h.post(body({ data: pdf(), fileName: 'same.pdf', contentType: 'application/pdf', key: 'idem-key-1' }));
  assert.equal(first.status, 201);
  const replay = await h.post(body({ data: pdf(), fileName: 'same.pdf', contentType: 'application/pdf', key: 'idem-key-1' }));
  assert.equal(replay.status, 200);
  assert.equal(replay.body.replayed, true);
  assert.equal(replay.body.id, first.body.id);
  const conflict = await h.post(body({ data: pdf('different'), fileName: 'same.pdf', contentType: 'application/pdf', key: 'idem-key-1' }));
  assert.equal(conflict.status, 409);
  assert.equal(conflict.body.error, 'idempotency_conflict');
});

test('enforces per-identity quota and rate limit', async (t) => {
  const h = await startServer({ limits: { maxCountPerIdentity: 1, maxRatePerIdentity: 3, maxTotalBytesPerIdentity: 10 * 1024 * 1024 } });
  t.after(() => h.close());
  const first = await h.post(body({ data: pdf(), fileName: 'one.pdf', contentType: 'application/pdf', key: 'quota-key-1' }));
  assert.equal(first.status, 201);
  const second = await h.post(body({ data: pdf(), fileName: 'two.pdf', contentType: 'application/pdf', key: 'quota-key-2' }));
  assert.equal(second.status, 429);
  assert.equal(second.body.error, 'quota_exceeded');

  const h2 = await startServer({ limits: { maxCountPerIdentity: 100, maxRatePerIdentity: 2 } });
  t.after(() => h2.close());
  await h2.post(body({ data: pdf(), fileName: 'r1.pdf', contentType: 'application/pdf', key: 'rate-key-1' }));
  await h2.post(body({ data: pdf(), fileName: 'r2.pdf', contentType: 'application/pdf', key: 'rate-key-2' }));
  const third = await h2.post(body({ data: pdf(), fileName: 'r3.pdf', contentType: 'application/pdf', key: 'rate-key-3' }));
  assert.equal(third.status, 429);
  assert.equal(third.body.error, 'rate_limited');
});

test('rejects archive expansion bombs and unsupported compression', async (t) => {
  const h = await startServer();
  t.after(() => h.close());

  const many = makeZip(Array.from({ length: 1001 }, (_, index) => ({ name: `file-${index}.txt`, data: Buffer.from('x') })));
  const result = await h.post(body({ data: many, fileName: 'many.zip', contentType: 'application/zip', key: 'bomb-key-1' }));
  assert.equal(result.status, 422);
  assert.equal(result.body.error, 'zip_entry_count_limit');

  const zeros = Buffer.alloc(10 * 1024 * 1024);
  const compressed = deflateRawSync(zeros);
  const bomb = makeZip([{ name: 'zeros.bin', data: zeros, method: 8, compressed }]);
  const ratio = await h.post(body({ data: bomb, fileName: 'zeros.zip', contentType: 'application/zip', key: 'bomb-key-2' }));
  assert.equal(ratio.status, 422);
  assert.equal(ratio.body.error, 'zip_expansion_ratio');
});

test('fails closed without a scanner and rejects scanner failures', async (t) => {
  const unconfigured = await startServer({ scanCommand: '', allowUnscanned: false });
  t.after(() => unconfigured.close());
  const noScanner = await unconfigured.post(body({ data: pdf(), fileName: 'paper.pdf', contentType: 'application/pdf', key: 'scan-key-1' }));
  assert.equal(noScanner.status, 422);
  assert.equal(noScanner.body.error, 'malware_scanner_unconfigured');

  const failing = await startServer({ scanCommand: '/bin/false' });
  t.after(() => failing.close());
  const badScan = await failing.post(body({ data: pdf(), fileName: 'paper.pdf', contentType: 'application/pdf', key: 'scan-key-2' }));
  assert.equal(badScan.status, 422);
  assert.equal(badScan.body.error, 'scan_exit_1');
});

test('receipts require auth and are not found for unknown ids', async (t) => {
  const h = await startServer();
  t.after(() => h.close());
  const created = await h.post(body({ data: pdf(), fileName: 'paper.pdf', contentType: 'application/pdf', key: 'receipt-key-1' }));
  assert.equal(created.status, 201);
  const ok = await fetch(`${h.base}/v1/attachments/${created.body.id}`, { headers: { authorization: 'Bearer test-token-' + 'x'.repeat(40) } });
  assert.equal(ok.status, 200);
  assert.equal((await ok.json()).id, created.body.id);
  const denied = await fetch(`${h.base}/v1/attachments/${created.body.id}`, { headers: { authorization: 'Bearer wrong' } });
  assert.equal(denied.status, 401);
  const missing = await fetch(`${h.base}/v1/attachments/${'a'.repeat(64)}`, { headers: { authorization: 'Bearer test-token-' + 'x'.repeat(40) } });
  assert.equal(missing.status, 404);
});
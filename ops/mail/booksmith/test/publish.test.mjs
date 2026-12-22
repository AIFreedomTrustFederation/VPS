import { test } from 'node:test';
import assert from 'node:assert/strict';
import { mkdtemp, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { publishPublication, PublicationError } from '../publish.mjs';

async function fixture(name = 'book.pdf') {
  const dir = await mkdtemp(join(tmpdir(), 'aift-book-'));
  const filePath = join(dir, name);
  const data = Buffer.from('%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF\n');
  await writeFile(filePath, data);
  return { dir, filePath, data, sha256: (await import('node:crypto')).createHash('sha256').update(data).digest('hex') };
}

function mockFetch(attachments) {
  let calls = 0;
  return async (url, init) => {
    calls += 1;
    if (!url.endsWith('/v1/attachments')) throw new Error('unexpected_url');
    const mode = attachments[calls - 1];
    if (mode === 500) return new Response(JSON.stringify({ error: 'temporary' }), { status: 500, headers: { 'content-type': 'application/json' } });
    return new Response(JSON.stringify({
      id: 'a'.repeat(64),
      status: 'accepted',
      sha256: JSON.parse(init.body).sha256,
      size: JSON.parse(init.body).size,
      fileName: JSON.parse(init.body).fileName,
      contentType: JSON.parse(init.body).contentType,
      recipient: JSON.parse(init.body).recipient,
      identity: JSON.parse(init.body)['x-aift-identity'] || 'agent:test',
      scan: 'clean',
    }), { status: 201, headers: { 'content-type': 'application/json' } });
  };
}

test('Booksmith verifies the hash and uploads through the attachment path', async () => {
  const book = await fixture();
  const fetchImpl = mockFetch([201]);
  const result = await publishPublication({
    filePath: book.filePath,
    expectedSha256: book.sha256,
    recipient: 'reader@example.com',
    identity: 'booksmith:publication',
    idempotencyKey: 'booksmith-key-1',
    attachmentBaseUrl: 'http://127.0.0.1:8788',
    token: 'token',
    fetchImpl,
  });
  assert.equal(result.status, 'uploaded');
  assert.equal(result.receipt.id, 'a'.repeat(64));
  assert.equal(result.sent, false);
});

test('rejects a hash mismatch and unsupported formats before upload', async () => {
  const book = await fixture();
  await assert.rejects(() => publishPublication({
    filePath: book.filePath,
    expectedSha256: '0'.repeat(64),
    recipient: 'reader@example.com',
    identity: 'booksmith:publication',
    idempotencyKey: 'booksmith-key-2',
    attachmentBaseUrl: 'http://127.0.0.1:8788',
    token: 'token',
    fetchImpl: mockFetch([]),
  }), PublicationError);

  const exePath = join(book.dir, 'book.exe');
  await writeFile(exePath, book.data);
  await assert.rejects(() => publishPublication({
    filePath: exePath,
    expectedSha256: book.sha256,
    recipient: 'reader@example.com',
    identity: 'booksmith:publication',
    idempotencyKey: 'booksmith-key-3',
    attachmentBaseUrl: 'http://127.0.0.1:8788',
    token: 'token',
    fetchImpl: mockFetch([]),
  }), PublicationError);
});

test('retries temporary upload failures with the same idempotency key', async () => {
  const book = await fixture();
  const fetchImpl = mockFetch([500, 201]);
  let observedKey;
  const wrapping = async (url, init) => {
    observedKey = JSON.parse(init.body).idempotencyKey;
    return fetchImpl(url, init);
  };
  const result = await publishPublication({
    filePath: book.filePath,
    expectedSha256: book.sha256,
    recipient: 'reader@example.com',
    identity: 'booksmith:publication',
    idempotencyKey: 'booksmith-key-4',
    attachmentBaseUrl: 'http://127.0.0.1:8788',
    token: 'token',
    fetchImpl: wrapping,
    retries: 1,
  });
  assert.equal(result.status, 'uploaded');
  assert.equal(observedKey, 'booksmith-key-4');
});

test('calls the supplied gateway hook after upload', async () => {
  const book = await fixture();
  let sent;
  const result = await publishPublication({
    filePath: book.filePath,
    expectedSha256: book.sha256,
    recipient: 'reader@example.com',
    identity: 'booksmith:publication',
    idempotencyKey: 'booksmith-key-5',
    attachmentBaseUrl: 'http://127.0.0.1:8788',
    token: 'token',
    fetchImpl: mockFetch([201]),
    gatewaySend: async (message) => { sent = message; return { ok: true, id: 'msg-1' }; },
  });
  assert.equal(result.sent, true);
  assert.equal(sent.to, 'reader@example.com');
  assert.equal(sent.attachmentReceiptId, 'a'.repeat(64));
});
test('supports direct MIME delivery through /v1/attachments/:id/deliver with distinct states', async () => {
  const book = await fixture();
  const calls = [];
  const fetchImpl = async (url, init) => {
    calls.push({ url, method: init.method, headers: init.headers, body: JSON.parse(init.body) });
    if (url.endsWith('/v1/attachments')) {
      return {
        ok: true,
        status: 201,
        json: async () => ({ id: 'b'.repeat(64), status: 'accepted', sha256: book.sha256 }),
      };
    }
    if (url.endsWith(`/v1/attachments/${'b'.repeat(64)}/deliver`)) {
      return {
        ok: true,
        status: 200,
        json: async () => ({
          uploadReceipt: { id: 'b'.repeat(64), status: 'accepted' },
          delivery: { deliveryId: 'c'.repeat(64), status: 'smtp_accepted', attempts: 1 },
          retrieval: { status: 'unverified', retrievedAt: null, retrievedSha256: null, mailboxUid: null },
        }),
      };
    }
    throw new Error(`unexpected url: ${url}`);
  };
  const result = await publishPublication({
    filePath: book.filePath,
    expectedSha256: book.sha256,
    recipient: 'reader@mail.aifreedomtrust.com',
    identity: 'fiam:booksmith',
    idempotencyKey: 'booksmith-deliver-1',
    attachmentBaseUrl: 'http://127.0.0.1:8788',
    token: 'token',
    deliver: true,
    from: 'booksmith@mail.aifreedomtrust.com',
    fetchImpl,
  });
  assert.equal(calls.length, 2);
  assert.equal(result.status, 'smtp_accepted');
  assert.equal(result.sent, true);
  assert.equal(result.uploadReceipt.status, 'accepted');
  assert.equal(result.delivery.status, 'smtp_accepted');
  assert.equal(result.retrieval.status, 'unverified');
});

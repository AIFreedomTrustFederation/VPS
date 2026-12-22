// V17 outbox regression tests: concurrent deliver / reconcile calls for one
// delivery must invoke transport.send exactly once, while crash recovery of a
// leftover "attempting" record from a prior process must still deliver it once.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { appendFile, mkdtemp, readFile, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { createHash } from 'node:crypto';
import { createAttachmentServer } from '../src/server.mjs';

const TOKEN = 'v17-inflight-token-' + 'z'.repeat(32);
const PRINCIPAL = 'fiam:v17-inflight';

function makePdf(tag) {
  return Buffer.from('%PDF-1.4\n1 0 obj<</Type/Catalog>>endobj\ntrailer<<>>\n%%EOF\n' + tag + '\n');
}

function submitPayload({ data, key }) {
  return {
    idempotencyKey: key,
    recipient: 'reader@mail.aifreedomtrust.com',
    fileName: 'doc.pdf',
    contentType: 'application/pdf',
    size: data.length,
    sha256: createHash('sha256').update(data).digest('hex'),
    data: data.toString('base64'),
  };
}

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

// Transport whose send blocks until released, so attempts overlap deterministically.
function gatedTransport() {
  const calls = [];
  let release;
  const gate = new Promise((resolve) => { release = resolve; });
  let started;
  const firstStarted = new Promise((resolve) => { started = resolve; });
  return {
    calls,
    release: () => release(),
    firstStarted,
    async send(msg) {
      calls.push(msg.deliveryId);
      started();
      await gate;
      return { transport: 'mock-smtp', smtpCode: 250, messageId: '<v17-' + calls.length + '@mail.aifreedomtrust.com>' };
    },
  };
}

async function startServer(dataDir, transport) {
  const srv = await createAttachmentServer({
    dataDir,
    credentials: [{ token: TOKEN, principal: PRINCIPAL }],
    scanCommand: '/bin/true',
    transport,
  });
  await new Promise((resolve) => srv.server.listen(0, '127.0.0.1', resolve));
  return { srv, baseUrl: 'http://127.0.0.1:' + srv.server.address().port };
}

async function stopServer(srv) {
  await new Promise((resolve) => srv.server.close(resolve));
}

async function upload(baseUrl, key, tag) {
  const res = await fetch(baseUrl + '/v1/attachments', {
    method: 'POST',
    headers: { authorization: 'Bearer ' + TOKEN, 'content-type': 'application/json' },
    body: JSON.stringify(submitPayload({ data: makePdf(tag), key })),
  });
  assert.equal(res.status, 201);
  return res.json();
}

function deliver(baseUrl, receiptId, deliveryKey = 'v17-same-delivery-key') {
  return fetch(baseUrl + '/v1/attachments/' + receiptId + '/deliver', {
    method: 'POST',
    headers: { authorization: 'Bearer ' + TOKEN, 'content-type': 'application/json' },
    body: JSON.stringify({ deliveryKey }),
  });
}

function reconcile(baseUrl) {
  return fetch(baseUrl + '/v1/deliveries/reconcile', {
    method: 'POST',
    headers: { authorization: 'Bearer ' + TOKEN },
  });
}

async function deliveryRows(srv) {
  return (await readFile(srv.dirs.deliveries, 'utf8')).trim().split('\n').map((l) => JSON.parse(l));
}

test('V17 race: two concurrent delivers with the same delivery key send exactly once', { timeout: 15000 }, async (t) => {
  const dataDir = await mkdtemp(join(tmpdir(), 'aift-v17-race1-'));
  t.after(() => rm(dataDir, { recursive: true, force: true }));
  const transport = gatedTransport();
  const { srv, baseUrl } = await startServer(dataDir, transport);
  t.after(() => stopServer(srv));
  t.after(() => transport.release());

  const receipt = await upload(baseUrl, 'v17-race1-upload', 'race1');
  const p1 = deliver(baseUrl, receipt.id);
  await transport.firstStarted;
  const p2 = deliver(baseUrl, receipt.id);
  const p3 = deliver(baseUrl, receipt.id);
  await sleep(100);
  assert.equal(transport.calls.length, 1, 'concurrent delivers must not start a second send');
  transport.release();
  const results = await Promise.all([p1, p2, p3]);
  const bodies = await Promise.all(results.map((r) => r.json()));
  for (let i = 0; i < results.length; i += 1) {
    assert.equal(results[i].status, 200);
    assert.equal(bodies[i].delivery.status, 'smtp_accepted');
  }
  assert.equal(bodies[0].delivery.deliveryId, bodies[1].delivery.deliveryId);
  assert.equal(bodies[0].delivery.deliveryId, bodies[2].delivery.deliveryId);
  assert.equal(bodies[1].delivery.attempts, 1);
  assert.equal(transport.calls.length, 1);

  // Sequential re-delivery after acceptance stays idempotent.
  const again = await deliver(baseUrl, receipt.id);
  assert.equal(again.status, 200);
  assert.equal(transport.calls.length, 1);
});

test('V17 race: in-flight deliver plus concurrent reconcile sends exactly once', { timeout: 15000 }, async (t) => {
  const dataDir = await mkdtemp(join(tmpdir(), 'aift-v17-race2-'));
  t.after(() => rm(dataDir, { recursive: true, force: true }));
  const transport = gatedTransport();
  const { srv, baseUrl } = await startServer(dataDir, transport);
  t.after(() => stopServer(srv));
  t.after(() => transport.release());

  const receipt = await upload(baseUrl, 'v17-race2-upload', 'race2');
  const pDeliver = deliver(baseUrl, receipt.id);
  await transport.firstStarted;

  // Record is persisted as "attempting" while the send is in flight.
  assert.equal((await deliveryRows(srv)).at(-1).status, 'attempting');

  const pRec1 = reconcile(baseUrl);
  const pRec2 = srv.reconcileDeliveries({ force: true });
  await sleep(100);
  assert.equal(transport.calls.length, 1, 'reconcile must not re-send an in-flight delivery');
  transport.release();
  const d = await pDeliver;
  assert.equal(d.status, 200);
  const dBody = await d.json();
  assert.equal(dBody.delivery.status, 'smtp_accepted');
  const r1 = await pRec1;
  assert.equal(r1.status, 200);
  const r1Body = await r1.json();
  assert.equal(r1Body.reconciled, 0, 'reconcile skips deliveries in flight in this process');
  await pRec2;
  assert.equal(transport.calls.length, 1);

  const after = await reconcile(baseUrl);
  assert.equal((await after.json()).reconciled, 0);
  assert.equal(transport.calls.length, 1);
});

test('V17 race: concurrent reconcile calls for a queued delivery send exactly once', { timeout: 15000 }, async (t) => {
  const dataDir = await mkdtemp(join(tmpdir(), 'aift-v17-race3-'));
  t.after(() => rm(dataDir, { recursive: true, force: true }));

  // Phase 1: queue a delivery without a transport, leaving it retry_scheduled (due with force).
  const first = await startServer(dataDir, null);
  const receipt = await upload(first.baseUrl, 'v17-race3-upload', 'race3');
  const queued = await deliver(first.baseUrl, receipt.id);
  assert.equal(queued.status, 202);
  const queuedBody = await queued.json();
  assert.equal(queuedBody.delivery.status, 'retry_scheduled');
  await stopServer(first.srv);

  // Phase 2: restart with a gated transport and fire concurrent reconciles.
  const transport = gatedTransport();
  const { srv, baseUrl } = await startServer(dataDir, transport);
  t.after(() => stopServer(srv));
  t.after(() => transport.release());
  const reconciles = Promise.all([
    reconcile(baseUrl),
    reconcile(baseUrl),
    srv.reconcileDeliveries({ force: true }),
    reconcile(baseUrl),
  ]);
  await transport.firstStarted;
  await sleep(100);
  assert.equal(transport.calls.length, 1, 'concurrent reconciles must not send twice');
  transport.release();
  const [r1, r2, , r4] = await reconciles;
  for (const r of [r1, r2, r4]) assert.equal(r.status, 200);
  assert.equal(transport.calls.length, 1);

  const status = await fetch(baseUrl + '/v1/deliveries/' + queuedBody.delivery.deliveryId, {
    headers: { authorization: 'Bearer ' + TOKEN },
  });
  assert.equal((await status.json()).delivery.status, 'smtp_accepted');
  const again = await reconcile(baseUrl);
  assert.equal((await again.json()).reconciled, 0);
  assert.equal(transport.calls.length, 1);
});

test('V17 crash recovery: leftover attempting row from a prior process is delivered once by reconcile', { timeout: 15000 }, async (t) => {
  const dataDir = await mkdtemp(join(tmpdir(), 'aift-v17-crash-'));
  t.after(() => rm(dataDir, { recursive: true, force: true }));

  const first = await startServer(dataDir, null);
  const receipt = await upload(first.baseUrl, 'v17-crash-upload', 'crash');
  const queued = await deliver(first.baseUrl, receipt.id);
  assert.equal(queued.status, 202);
  const deliveryId = (await queued.json()).delivery.deliveryId;
  await stopServer(first.srv);

  // Simulate a crash mid-send: the last persisted row for the delivery is "attempting".
  const last = (await deliveryRows(first.srv)).filter((row) => row.deliveryId === deliveryId).at(-1);
  await appendFile(first.srv.dirs.deliveries, JSON.stringify({
    ...last, status: 'attempting', attempts: last.attempts + 1, lastAttemptAt: new Date().toISOString(),
  }) + '\n');

  const sent = [];
  const transport = {
    async send(msg) {
      sent.push(msg.deliveryId);
      return { transport: 'mock-smtp', smtpCode: 250, messageId: '<v17-crash@mail.aifreedomtrust.com>' };
    },
  };
  const { srv, baseUrl } = await startServer(dataDir, transport);
  t.after(() => stopServer(srv));
  const res = await reconcile(baseUrl);
  assert.equal(res.status, 200);
  const body = await res.json();
  assert.equal(body.reconciled, 1);
  assert.equal(body.deliveries[0].deliveryId, deliveryId);
  assert.equal(body.deliveries[0].status, 'smtp_accepted');
  assert.equal(sent.length, 1);
  assert.equal(sent[0], deliveryId);

  const again = await reconcile(baseUrl);
  assert.equal((await again.json()).reconciled, 0);
  assert.equal(sent.length, 1);
});

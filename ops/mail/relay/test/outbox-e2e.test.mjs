import test from 'node:test';
import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { mkdtempSync, mkdirSync, writeFileSync, rmSync, readFileSync, readdirSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { createServer } from 'node:http';
import { randomBytes, generateKeyPairSync, randomUUID } from 'node:crypto';
import { verifyStorageReceipt } from '../src/native-receipt.mjs';
import { verificationLink, signWebhook } from './fixtures/gateway/email.mjs';
import { NativeOutbox } from '../src/native-outbox.mjs';

const MAIN = fileURLToPath(new URL('../src/main.mjs', import.meta.url));
const FROM = 'AI Freedom Trust Federation <no-reply@mail.aifreedomtrust.com>';
const BASE = 'https://booksmith.aifreedomtrust.com';
const A_SECRET = 'e2e-a-secret-0123456789abcdef0123456789';
const B_SECRET = 'e2e-b-secret-0123456789abcdef0123456789';
const HASH_KEY = 'e2e-hash-key-0123456789abcdef0123456789';
const MB_TOKEN = 'e2e-mailbox-token-0123456789abcdef0123';
const DOMAIN = 'node-b.aift.test';
const RECIPIENT = `zechariah@${DOMAIN}`;

function secretFile(dir, name, value) {
  const path = join(dir, name);
  writeFileSync(path, value, { mode: 0o600 });
  return path;
}

async function freePort() {
  const server = createServer();
  await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve));
  const port = server.address().port;
  await new Promise((resolve) => server.close(resolve));
  return port;
}

async function waitFor(url, timeoutMs, logs = []) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    try {
      const res = await fetch(url);
      if (res.ok) return;
    } catch { /* not up yet */ }
    await new Promise((resolve) => setTimeout(resolve, 100));
  }
  throw new Error(`timed out waiting for ${url}; logs:\n${logs.join('')}`);
}

function spawnRelay(env) {
  const child = spawn(process.execPath, [MAIN], { env: { ...process.env, ...env }, stdio: ['ignore', 'pipe', 'pipe'] });
  const logs = [];
  child.stdout.on('data', (d) => logs.push(String(d)));
  child.stderr.on('data', (d) => logs.push(String(d)));
  return {
    child,
    logs,
    url: `http://127.0.0.1:${env.MAIL_RELAY_PORT}`,
    stop: (signal = 'SIGTERM') => new Promise((resolve) => {
      child.once('exit', resolve);
      child.kill(signal);
      setTimeout(() => { try { child.kill('SIGKILL'); } catch { /* already gone */ } resolve(); }, 3000);
    }),
  };
}

function relayEnv({ dir, port, hmacSecret, mailboxToken, mailboxDir, routesFile, outbox = null, nativeIdentity = null, mailboxKeyFile = null, leasePeersFile = null }) {
  const env = {
    MAIL_FROM: FROM,
    MAIL_PUBLIC_BASE_URL: BASE,
    MAIL_RELAY_HMAC_SECRET_FILE: secretFile(dir, 'hmac-secret', hmacSecret),
    MAIL_RELAY_HASH_KEY_FILE: secretFile(dir, 'hash-key', HASH_KEY),
    MAIL_RELAY_PORT: String(port),
    MAIL_RELAY_STATE_DIR: dir,
    MAIL_RELAY_KILL_FILE: join(dir, 'KILL'),
    MOX_WEBAPI_URL: 'http://127.0.0.1:9/webapi/v0/',
    MOX_WEBAPI_PASSWORD_FILE: secretFile(dir, 'mox-password', 'mox-password-0123456789abcdef0123456789'),
    MOX_WEBHOOK_TOKEN_FILE: secretFile(dir, 'webhook-token', 'webhook-token-0123456789abcdef0123456789'),
  };
  if (mailboxToken) env.MAIL_MAILBOX_TOKEN_FILE = secretFile(dir, 'mailbox-token', mailboxToken);
  if (mailboxDir) env.MAIL_MAILBOX_DIR = mailboxDir;
  if (routesFile) { env.MAIL_NATIVE_ROUTES_FILE = routesFile; env.MAIL_NATIVE_ALLOW_HTTP = '1'; }
  if (nativeIdentity) {
    env.MAIL_NATIVE_REQUIRE_SIGNED_RECEIPTS = '1';
    env.MAIL_NATIVE_NODE_ID = nativeIdentity.id;
    env.MAIL_NATIVE_RECEIPT_KEY_FILE = nativeIdentity.keyFile;
  }
  if (mailboxKeyFile) env.MAIL_MAILBOX_KEY_FILE = mailboxKeyFile;
  if (leasePeersFile) {
    env.MAIL_NATIVE_REQUIRE_LEASES = '1';
    env.MAIL_NATIVE_LEASE_PEERS_FILE = leasePeersFile;
  }
  if (outbox) {
    env.MAIL_OUTBOX_DIR = outbox.dir;
    env.MAIL_OUTBOX_KEY_FILE = outbox.keyFile;
    env.MAIL_OUTBOX_INTERVAL_MS = '250';
  }
  return env;
}

async function sendSigned(url, secret, body) {
  const raw = JSON.stringify(body);
  const res = await fetch(url, {
    method: 'POST',
    headers: { 'content-type': 'application/json', 'x-aift-signature': signWebhook(secret, Math.floor(Date.now() / 1000), raw) },
    body: raw,
  });
  return { status: res.status, json: await res.json() };
}

for (const strict of [false, true]) test(`AetherPost ${strict ? 'V5 strict leases' : 'V4 compatibility'}: encrypted outbox interruption recovery`, { timeout: 90000 }, async () => {
  const root = mkdtempSync(join(tmpdir(), 'aetherpost-v3-'));
  const dirA = join(root, 'a');
  const dirB = join(root, 'b');
  mkdirSync(dirA);
  mkdirSync(dirB);
  const outboxDir = join(root, 'a-outbox');
  const outboxKey = randomBytes(32);
  const outboxKeyFile = join(root, 'outbox-key');
  writeFileSync(outboxKeyFile, outboxKey, { mode: 0o600 });

  const pairA = generateKeyPairSync('ed25519'), pairB = generateKeyPairSync('ed25519');
  const privateA = secretFile(dirA,'receipt-private.pem',pairA.privateKey.export({type:'pkcs8',format:'pem'}));
  const privateB = secretFile(dirB,'receipt-private.pem',pairB.privateKey.export({type:'pkcs8',format:'pem'}));
  const publicB = secretFile(dirB,'receipt-public.pem',pairB.publicKey.export({type:'spki',format:'pem'}));
  const publicA = secretFile(dirA,'receipt-public.pem',pairA.publicKey.export({type:'spki',format:'pem'}));
  const mailboxKeyFile = secretFile(dirB,'mailbox-key',randomBytes(32));
  const mailboxKeyA = secretFile(dirA,'mailbox-key',randomBytes(32));
  const peersA = strict ? secretFile(dirA,'lease-peers.json',JSON.stringify([{nodeId:'node-b',publicKeyFile:publicB}])) : null;
  const peersB = strict ? secretFile(dirB,'lease-peers.json',JSON.stringify([{nodeId:'node-a',publicKeyFile:publicA}])) : null;
  const portB = await freePort();
  const routesFile = join(root, 'routes.json');
  writeFileSync(routesFile, JSON.stringify([{
    domain: DOMAIN,
    url: `http://127.0.0.1:${portB}`,
    secretFile: secretFile(dirB, 'b-hmac-secret', B_SECRET),
    from: FROM,
    receiptNodeId: 'node-b', receiptPublicKeyFile: publicB,
  }]), { mode: 0o600 });

  let a;
  let b;
  const startB = async () => {
    b = spawnRelay(relayEnv({ dir: dirB, port: portB, hmacSecret: B_SECRET, mailboxToken: MB_TOKEN, mailboxDir: join(root, 'b-mailbox'), mailboxKeyFile, leasePeersFile:peersB, nativeIdentity:{id:'node-b',keyFile:privateB} }));
    await waitFor(`${b.url}/healthz`, 10000, b.logs);
  };
  const startA = async () => {
    const portA = await freePort();
    a = spawnRelay(relayEnv({
      dir: dirA, port: portA, hmacSecret: A_SECRET,
      routesFile,
      mailboxDir: join(root, 'a-mailbox'),
      outbox: { dir: outboxDir, keyFile: outboxKeyFile },
      nativeIdentity:{id:'node-a',keyFile:privateA}, mailboxKeyFile:strict ? mailboxKeyA : null, leasePeersFile:peersA,
    }));
    await waitFor(`${a.url}/healthz`, 10000, a.logs);
    return a.url;
  };

  const link = verificationLink(BASE, 'v3-token-0123456789abcdef');
  const message = { to: RECIPIENT, subject: 'V3 durable recovery', text: `Original message\\n\\nOpen ${link}\\n\\nAIFT` };

  try {
    // A with the encrypted outbox, B stopped: the send must persist and stay pending.
    const aUrl = await startA();
    const request = {from:FROM,...message,requestId:randomUUID(),requestCreatedAt:Date.now()};
    const sent = await sendSigned(`${aUrl}/v1/send`, A_SECRET, request);
    assert.equal(sent.status, 202);
    assert.equal(sent.json.delivery, 'pending');
    assert.equal(sent.json.status, 'accepted');
    const id = sent.json.id;
    assert.match(id, /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i);
    assert.equal(sent.json.wireId === undefined, false);
    assert.match(sent.json.wireId, /^[0-9a-f]{64}$/);
    const retried = await sendSigned(`${aUrl}/v1/send`, A_SECRET, request);
    assert.equal(retried.status,202); assert.equal(retried.json.id,id);
    const conflict = await sendSigned(`${aUrl}/v1/send`, A_SECRET, {...request,subject:'changed'});
    assert.equal(conflict.status,409); assert.equal(conflict.json.error,'admission_conflict');
    assert.equal((await (await fetch(`${aUrl}/healthz`)).json()).sentToday,1);

    // The queue record is encrypted and contains no plaintext.
    const q = new NativeOutbox({ dir: outboxDir, key: outboxKey });
    const queued = q.get(id);
    assert.ok(queued);
    assert.equal(queued.state, 'queued');
    assert.equal(queued.envelope.id, id);
    assert.equal(queued.envelope.from, FROM);
    assert.equal(queued.envelope.to, RECIPIENT);
    assert.equal(queued.envelope.subject, message.subject);
    assert.equal(queued.envelope.text, message.text);
    for (const file of readdirSync(outboxDir).filter((f) => f.endsWith('.json'))) {
      const disk = readFileSync(join(outboxDir, file), 'utf8');
      assert.ok(!disk.includes(message.text));
      assert.ok(!disk.includes(message.subject));
    }

    // Terminate the sending process; restart it with the same storage; the queue record survives.
    await a.stop('SIGKILL');
    const kill = join(dirA, 'KILL');
    writeFileSync(kill, 'disabled');
    await startA();
    const afterRestart = new NativeOutbox({ dir: outboxDir, key: outboxKey }).get(id);
    assert.ok(afterRestart);
    assert.equal(afterRestart.state, 'queued');
    assert.deepEqual(afterRestart.envelope, queued.envelope);

    // Restart the receiving node; the scheduled worker automatically delivers the original.
    await startB();
    await new Promise(r => setTimeout(r, 1500));
    const stopped = await (await fetch(`${b.url}/v1/mailbox`, { headers: { authorization: `Bearer ${MB_TOKEN}` } })).json();
    assert.equal(stopped.count, 0, 'disabled startup/scheduler must not deliver');
    assert.equal(new NativeOutbox({ dir: outboxDir, key: outboxKey }).get(id).state, 'queued');
    if (strict) {
      const denied = await sendSigned(`${b.url}/v1/deliver`, B_SECRET, queued.envelope);
      assert.equal(denied.status, 401, 'valid HMAC without lease cannot write mailbox');
      assert.equal(denied.json.error, 'lease_required');
    }
    rmSync(kill);
    const deadline = Date.now() + 15000;
    let mailbox = null;
    while (Date.now() < deadline) {
      const res = await fetch(`${b.url}/v1/mailbox`, { headers: { authorization: `Bearer ${MB_TOKEN}` } });
      mailbox = await res.json();
      if (mailbox.count >= 1) break;
      await new Promise((r) => setTimeout(r, 100));
    }
    assert.equal(mailbox.count, 1, 'exactly one logical mailbox entry');
    const stored = mailbox.messages[0];
    assert.equal(stored.id, id);
    assert.equal(stored.from, FROM);
    assert.equal(stored.to, RECIPIENT);
    assert.equal(stored.subject, message.subject);
    assert.equal(stored.text, message.text);

    // The durable terminal state carries the authenticated receipt bound to the original id/digest/node/auth.
    let terminal;
    const receiptDeadline = Date.now() + 5000;
    do {
      terminal = new NativeOutbox({ dir: outboxDir, key: outboxKey }).get(id);
      if (terminal.state === 'delivered') break;
      await new Promise(r => setTimeout(r, 50));
    } while (Date.now() < receiptDeadline);
    assert.equal(terminal.state, 'delivered');
    assert.equal(terminal.receipt.id, id);
    assert.equal(terminal.receipt.wireId, sent.json.wireId);
    assert.equal(terminal.receipt.node, `127.0.0.1:${portB}`);
    assert.equal(terminal.receipt.auth, 'hmac-v1');
    assert.equal(terminal.receipt.nodeId,'node-b');
    assert.equal(verifyStorageReceipt({...terminal.receipt,stored:true,delivery:'native'}, {id,wireId:sent.json.wireId,recipient:RECIPIENT,nodeId:'node-b',publicKey:pairB.publicKey}),true);
    const diskMailbox = readFileSync(join(root,'b-mailbox',id+'.json'),'utf8');
    assert.ok(!diskMailbox.includes(message.subject)); assert.ok(!diskMailbox.includes(RECIPIENT));

    // Restart both processes; the completed message must not be redelivered.
    await a.stop('SIGKILL');
    await b.stop('SIGKILL');
    const restartedUrl = await startA();
    await startB();
    const afterRetry = await sendSigned(`${restartedUrl}/v1/send`, A_SECRET, request);
    assert.equal(afterRetry.status,202); assert.equal(afterRetry.json.id,id); assert.equal(afterRetry.json.delivery,'native');
    assert.equal((await (await fetch(`${restartedUrl}/healthz`)).json()).sentToday,1);
    await new Promise((r) => setTimeout(r, 1500));
    const afterBoth = await (await fetch(`${b.url}/v1/mailbox`, { headers: { authorization: `Bearer ${MB_TOKEN}` } })).json();
    assert.equal(afterBoth.count, 1, 'no redelivery after both processes restart');
    const terminalAgain = new NativeOutbox({ dir: outboxDir, key: outboxKey }).get(id);
    assert.equal(terminalAgain.state, 'delivered');
    if (strict) {
      const denied = await sendSigned(`${b.url}/v1/deliver`, B_SECRET, queued.envelope);
      assert.equal(denied.status, 401, 'even duplicate acknowledgments require a lease');
    }
  } finally {
    if (a) await a.stop('SIGTERM');
    if (b) await b.stop('SIGTERM');
    rmSync(root, { recursive: true, force: true });
  }
});

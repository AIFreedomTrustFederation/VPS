import test from 'node:test';
import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { mkdtempSync, mkdirSync, writeFileSync, rmSync, readFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { createServer } from 'node:http';
import { FetchEmailSender, signWebhook, verificationLink } from './fixtures/gateway/email.mjs';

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
    } catch {
      // not up yet
    }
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
      setTimeout(() => {
        try { child.kill('SIGKILL'); } catch { /* already gone */ }
        resolve();
      }, 3000);
    }),
  };
}

function relayEnv({ dir, port, hmacSecret, mailboxToken, mailboxDir, routesFile }) {
  return {
    MAIL_FROM: FROM,
    MAIL_PUBLIC_BASE_URL: BASE,
    MAIL_RELAY_HMAC_SECRET_FILE: secretFile(dir, 'hmac-secret', hmacSecret),
    MAIL_RELAY_HASH_KEY_FILE: secretFile(dir, 'hash-key', HASH_KEY),
    MAIL_RELAY_PORT: String(port),
    MAIL_RELAY_STATE_DIR: dir,
    MOX_WEBAPI_URL: 'http://127.0.0.1:9/webapi/v0/',
    MOX_WEBAPI_PASSWORD_FILE: secretFile(dir, 'mox-password', 'mox-password-0123456789abcdef0123456789'),
    MOX_WEBHOOK_TOKEN_FILE: secretFile(dir, 'webhook-token', 'webhook-token-0123456789abcdef0123456789'),
    ...(mailboxToken ? { MAIL_MAILBOX_TOKEN_FILE: secretFile(dir, 'mailbox-token', mailboxToken) } : {}),
    ...(mailboxDir ? { MAIL_MAILBOX_DIR: mailboxDir } : {}),
    ...(routesFile ? { MAIL_NATIVE_ROUTES_FILE: routesFile, MAIL_NATIVE_ALLOW_HTTP: '1' } : {}),
  };
}

test('AetherPost vertical slice: two real relay processes, native delivery, restart recovery, authenticated display', { timeout: 90000 }, async () => {
  const root = mkdtempSync(join(tmpdir(), 'aetherpost-slice-'));
  const dirA = join(root, 'a');
  const dirB = join(root, 'b');
  mkdirSync(dirA);
  mkdirSync(dirB);

  // Reserve the mailbox node's port first, then the router's, so they cannot collide.
  const portB = await freePort();
  const routesFile = join(root, 'routes.json');
  writeFileSync(routesFile, JSON.stringify([{
    domain: DOMAIN,
    url: `http://127.0.0.1:${portB}`,
    secretFile: secretFile(dirB, 'b-hmac-secret', B_SECRET),
    from: FROM,
  }]), { mode: 0o600 });

  let a;
  let b;
  const startB = async () => {
    b = spawnRelay(relayEnv({ dir: dirB, port: portB, hmacSecret: B_SECRET, mailboxToken: MB_TOKEN, mailboxDir: join(root, 'b-mailbox') }));
    await waitFor(`${b.url}/healthz`, 10000, b.logs);
  };

  const link = verificationLink(BASE, 'slice-token-0123456789abcdef');
  const message = { to: RECIPIENT, subject: 'AetherPost vertical slice', text: `Hello from node A\n\nOpen ${link}\n\nAIFT` };

  try {
    await startB();
    const portA = await freePort();
    a = spawnRelay(relayEnv({ dir: dirA, port: portA, hmacSecret: A_SECRET, routesFile, mailboxDir: join(root, 'a-mailbox') }));
    await waitFor(`${a.url}/healthz`, 10000, a.logs);

    // 1. Real gateway sender -> node A relay -> native HTTP -> node B mailbox.
    const sender = new FetchEmailSender({
      url: `${a.url}/v1/send`,
      secret: A_SECRET,
      from: FROM,
      allowHttp: true,
    });
    await sender.send(message);

    // 2. Display through B's authenticated mailbox; unauthorized access refused.
    const readMailbox = async () => (await fetch(`${b.url}/v1/mailbox`, { headers: { authorization: `Bearer ${MB_TOKEN}` } })).json();
    const mailbox = await readMailbox();
    assert.equal(mailbox.count, 1);
    assert.equal(mailbox.messages[0].subject, message.subject);
    assert.equal(mailbox.messages[0].to, RECIPIENT);
    assert.ok(mailbox.messages[0].text.includes(link));
    assert.equal((await fetch(`${b.url}/v1/mailbox`)).status, 401);
    assert.equal((await fetch(`${b.url}/v1/mailbox`, { headers: { authorization: 'Bearer wrong-token-wrong-token-wrong-token-00' } })).status, 401);

    // 2b. Display through the authorized viewer: the shell carries no message
    // data, and the same render module the browser runs shows the message when
    // the authenticated token is supplied.
    const ui = await fetch(`${b.url}/v1/mailbox/ui`);
    assert.equal(ui.status, 200);
    assert.match(ui.headers.get('content-type'), /text\/html/);
    const uiHtml = await ui.text();
    assert.ok(uiHtml.includes('/v1/mailbox/ui-main.js'));
    assert.ok(!uiHtml.includes(message.text));
    assert.ok(!uiHtml.includes(message.subject));
    const uiMod = await import('../ui/mailbox-ui.js');
    const view = await uiMod.fetchMailbox(MB_TOKEN, { base: b.url });
    assert.equal(view.status, 200);
    const rendered = uiMod.renderMailbox(view.json.messages);
    assert.ok(rendered.includes(message.subject));
    assert.ok(rendered.includes(link));

    // 3. Relay state files stay body-free; the mailbox is the only body store.
    for (const dir of [dirA, dirB]) {
      const state = readFileSync(join(dir, 'relay-state.json'), 'utf8');
      assert.ok(!state.includes(link));
      assert.ok(!state.includes('AetherPost vertical slice'));
    }

    // 4. Restart B: the message persists and the id is stable.
    // Capture a direct B-signed fixture before the restart so the post-restart
    // replay uses node B's own signature.
    let fixtureRaw;
    let fixtureHeaders;
    const directSender = new FetchEmailSender({
      url: `${b.url}/v1/deliver`,
      secret: B_SECRET,
      from: FROM,
      allowHttp: true,
      fetchImpl: async (url, init) => { fixtureRaw = init.body; fixtureHeaders = init.headers; return fetch(url, init); },
    });
    await directSender.send({ to: RECIPIENT, subject: 'AetherPost direct fixture', text: `Direct fixture\n\nOpen ${verificationLink(BASE, 'slice-token-0')}\n\nAIFT` });
    assert.equal((await readMailbox()).count, 2);

    await b.stop('SIGTERM');
    await startB();
    const afterRestart = await readMailbox();
    assert.equal(afterRestart.count, 2);
    assert.ok(afterRestart.messages.some((m) => m.subject === message.subject));

    // 5. Replay: exact captured B-signed request -> 409; same body with a fresh
    // B signature -> 409 (durable dedupe); still two messages.
    const replay = await fetch(`${b.url}/v1/deliver`, {
      method: 'POST',
      headers: { 'content-type': 'application/json', 'x-aift-signature': fixtureHeaders['x-aift-signature'] },
      body: fixtureRaw,
    });
    assert.equal(replay.status, 409);
    await replay.text();
    const replay2 = await fetch(`${b.url}/v1/deliver`, {
      method: 'POST',
      headers: {
        'content-type': 'application/json',
        'x-aift-signature': signWebhook(B_SECRET, Math.floor(Date.now() / 1000) + 2, fixtureRaw),
      },
      body: fixtureRaw,
    });
    assert.equal(replay2.status, 409);
    await replay2.text();
    const afterDuplicate = await readMailbox();
    assert.equal(afterDuplicate.count, 2);

    // 6. Outage: B down -> A returns 502, no Mox fallback, no silent success.
    await b.stop('SIGKILL');
    const sender3 = new FetchEmailSender({ url: `${a.url}/v1/send`, secret: A_SECRET, from: FROM, allowHttp: true });
    const outage = { to: 'outage@node-b.aift.test', subject: 'AetherPost outage recovery', text: `Second message\n\nOpen ${verificationLink(BASE, 'slice-token-2')}\n\nAIFT` };
    await assert.rejects(() => sender3.send(outage), /502/);
    const aState = JSON.parse(readFileSync(join(dirA, 'relay-state.json'), 'utf8'));
    assert.equal(aState.counters.native_delivered, 1);
    assert.ok(!aState.counters.queued, 'native recipients must not fall back to Mox');
    assert.equal(aState.counters.handoff_failed, 1);

    // 7. B restarts; the mailbox is live again and a new message is delivered
    // once and persisted. (A same-recipient resend inside the 60 s spacing
    // window is correctly refused with 429; that path is covered in-process.)
    await startB();
    const recovered = { to: 'recovered@node-b.aift.test', subject: 'AetherPost post-restart delivery', text: `Recovered after interruption\n\nOpen ${verificationLink(BASE, 'slice-token-3')}\n\nAIFT` };
    const sender4 = new FetchEmailSender({ url: `${a.url}/v1/send`, secret: A_SECRET, from: FROM, allowHttp: true });
    await sender4.send(recovered);
    const finalMailbox = await readMailbox();
    assert.equal(finalMailbox.count, 3);
    assert.ok(finalMailbox.messages.some((m) => m.subject === recovered.subject));
    assert.equal(JSON.parse(readFileSync(join(dirA, 'relay-state.json'), 'utf8')).counters.native_delivered, 2);
  } finally {
    if (a) await a.stop('SIGTERM');
    if (b) await b.stop('SIGTERM');
    rmSync(root, { recursive: true, force: true });
  }
});

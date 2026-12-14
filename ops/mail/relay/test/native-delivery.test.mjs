import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdtempSync, rmSync, readFileSync, readdirSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { FetchEmailSender, signWebhook, verificationLink } from './fixtures/gateway/email.mjs';
import { startRelay, testConfig, close, token, gatewayText, fakeClock, FROM, BASE, SECRET, B_SECRET, MB_TOKEN, B_DOMAIN, postSigned, startPair } from './helpers.mjs';

function payload(to = `zechariah@${B_DOMAIN}`, link = verificationLink(BASE, token())) {
  return { from: FROM, to, subject: 'Native delivery test', text: gatewayText(link) };
}

test('native delivery: gateway -> node A -> node B mailbox, no SMTP handoff, relay state stays body-free', async () => {
  const pair = await startPair();
  try {
    const link = verificationLink(BASE, token());
    const first = await postSigned(pair.a.url, payload(`zechariah@${B_DOMAIN}`, link));
    assert.equal(first.status, 202);
    assert.equal(first.json.delivery, 'native');
    assert.ok(first.json.id);
    assert.equal(pair.mox.calls.length, 0, 'native delivery must not call Mox');

    const box = await fetch(`${pair.b.url}/v1/mailbox`, { headers: { authorization: `Bearer ${MB_TOKEN}` } });
    assert.equal(box.status, 200);
    const body = await box.json();
    assert.equal(body.count, 1);
    assert.equal(body.messages[0].id, first.json.id);
    assert.equal(body.messages[0].to, `zechariah@${B_DOMAIN}`);
    assert.equal(body.messages[0].subject, 'Native delivery test');
    assert.ok(body.messages[0].text.includes(link));

    const files = readdirSync(`${pair.dirB}-mailbox`).filter((f) => f.endsWith('.json'));
    assert.equal(files.length, 1);
    assert.ok(readFileSync(join(`${pair.dirB}-mailbox`, files[0]), 'utf8').includes(link));

    for (const dir of [pair.dirA, pair.dirB]) {
      const state = readFileSync(join(dir, 'relay-state.json'), 'utf8');
      assert.ok(!state.includes(link));
      assert.ok(!state.includes('Native delivery test'));
    }
  } finally {
    await pair.close();
  }
});

test('native delivery: retries with a fresh signature deduplicate durably; direct replay is 409', async () => {
  const clock = fakeClock();
  const pair = await startPair({ clock });
  try {
    const body = payload(`zechariah@${B_DOMAIN}`, verificationLink(BASE, token()));
    const first = await postSigned(pair.a.url, body, { t: Math.floor(clock.now() / 1000) });
    assert.equal(first.status, 202);
    // Past the 60 s per-recipient spacing: same body, new signature through A.
    clock.advance(61_000);
    const retry = await postSigned(pair.a.url, body, { t: Math.floor(clock.now() / 1000) });
    assert.equal(retry.status, 202);
    assert.equal(retry.json.delivery, 'native');
    // Direct replay to B with a fresh signature: rejected, still one message.
    const replay = await postSigned(pair.b.url, body, { secret: B_SECRET, path: '/v1/deliver', t: Math.floor(clock.now() / 1000) });
    assert.equal(replay.status, 409);
    const box = await (await fetch(`${pair.b.url}/v1/mailbox`, { headers: { authorization: `Bearer ${MB_TOKEN}` } })).json();
    assert.equal(box.count, 1);
    assert.equal(box.messages[0].id, first.json.id);
  } finally {
    await pair.close();
  }
});

test('mailbox viewer: shell carries no message data, the render module escapes hostile text, and the authorized render shows the message', async () => {
  const pair = await startPair();
  try {
    const link = verificationLink(BASE, token());
    const body = payload(`zechariah@${B_DOMAIN}`, link);
    const delivered = await postSigned(pair.b.url, body, { secret: B_SECRET, path: '/v1/deliver' });
    assert.equal(delivered.status, 202);

    // The viewer shell is public but carries no message data.
    const shell = await fetch(`${pair.b.url}/v1/mailbox/ui`);
    assert.equal(shell.status, 200);
    assert.match(shell.headers.get('content-type'), /text\/html/);
    const html = await shell.text();
    assert.ok(html.includes('/v1/mailbox/ui-main.js'));
    assert.ok(!html.includes('Native delivery test'));
    assert.ok(!html.includes(delivered.json.id));

    // The render module is unit-testable and escapes hostile text.
    const mod = await import('../ui/mailbox-ui.js');
    const rendered = mod.renderMailbox([{ id: 'id1', from: 'a@b.test', subject: 'Subject', text: '<img src=x onerror=alert(1)>' }]);
    assert.ok(rendered.includes('&lt;img src=x onerror=alert(1)&gt;'));
    assert.ok(!rendered.includes('<img src=x'));
    assert.ok(mod.renderMailbox([]).includes('No messages'));

    // The authorized flow: the same render the browser runs, with the token.
    const view = await mod.fetchMailbox(MB_TOKEN, { base: pair.b.url });
    assert.equal(view.status, 200);
    const page = mod.renderMailbox(view.json.messages);
    assert.ok(page.includes('Native delivery test'));
    assert.ok(page.includes(link));
    assert.equal((await fetch(`${pair.b.url}/v1/mailbox`)).status, 401);
  } finally {
    await pair.close();
  }
});

test('native delivery boundary: bad signature 401, policy 422, mailbox auth enforced, endpoint disabled without token', async () => {
  const root = mkdtempSync(join(tmpdir(), 'relay-boundary-'));
  const pair = await startPair();
  const withMailboxNoToken = await startRelay({
    moxUrl: pair.mox.url,
    stateDir: join(root, 'x'),
    config: testConfig(),
  });
  const noMailbox = await startRelay({ moxUrl: pair.mox.url, config: testConfig() });
  try {
    const good = payload(`zechariah@${B_DOMAIN}`, verificationLink(BASE, token()));
    assert.equal((await postSigned(pair.b.url, good, { secret: 'wrong-secret-wrong-secret-wrong-secret-0000', path: '/v1/deliver' })).status, 401);
    const evil = payload(`zechariah@${B_DOMAIN}`, 'https://evil.example/login#verify-email=abc');
    assert.equal((await postSigned(pair.b.url, evil, { secret: B_SECRET, path: '/v1/deliver' })).status, 422);
    assert.equal((await (await fetch(`${pair.b.url}/v1/mailbox`, { headers: { authorization: `Bearer ${MB_TOKEN}` } })).json()).count, 0);

    assert.equal((await postSigned(pair.b.url, good, { secret: B_SECRET, path: '/v1/deliver' })).status, 202);
    assert.equal((await fetch(`${pair.b.url}/v1/mailbox`)).status, 401);
    assert.equal((await fetch(`${pair.b.url}/v1/mailbox`, { headers: { authorization: 'Bearer wrong-token-wrong-token-wrong-token-00' } })).status, 401);
    const ok = await fetch(`${pair.b.url}/v1/mailbox`, { headers: { authorization: `Bearer ${MB_TOKEN}` } });
    assert.equal(ok.status, 200);
    assert.equal((await ok.json()).count, 1);

    // Mailbox endpoint disabled without a token; deliver refused without a mailbox.
    assert.equal((await fetch(`${withMailboxNoToken.url}/v1/mailbox`)).status, 404);
    assert.equal((await postSigned(noMailbox.url, good, { secret: SECRET, path: '/v1/deliver' })).status, 503);
  } finally {
    await close(pair.a.server, pair.b.server, pair.mox.server, withMailboxNoToken.server, noMailbox.server);
    rmSync(root, { recursive: true, force: true });
    rmSync(pair.dirA, { recursive: true, force: true });
    rmSync(pair.dirB, { recursive: true, force: true });
    rmSync(`${pair.dirA}-mailbox`, { recursive: true, force: true });
    rmSync(`${pair.dirB}-mailbox`, { recursive: true, force: true });
  }
});

test('native delivery: message persists across a relay restart and replay stays rejected', async () => {
  const pair = await startPair();
  try {
    const body = payload(`zechariah@${B_DOMAIN}`, verificationLink(BASE, token()));
    // Direct B-signed delivery, the native receiver path, for the replay fixture.
    const first = await postSigned(pair.b.url, body, { secret: B_SECRET, path: '/v1/deliver' });
    assert.equal(first.status, 202);
    const id = first.json.id;

    await close(pair.b.server);
    const bPort = Number(new URL(pair.b.url).port);
    pair.b = await startRelay({
      moxUrl: pair.mox.url,
      stateDir: pair.dirB,
      port: bPort,
      config: testConfig({ hmacSecrets: [B_SECRET], mailboxToken: MB_TOKEN }),
    });

    // Routing still works after the restart, with a different body.
    const routedBody = payload(`zechariah@${B_DOMAIN}`, verificationLink(BASE, token()));
    const viaRouter = await postSigned(pair.a.url, routedBody);
    assert.equal(viaRouter.status, 202);
    assert.equal(viaRouter.json.delivery, 'native');

    const after = await (await fetch(`${pair.b.url}/v1/mailbox`, { headers: { authorization: `Bearer ${MB_TOKEN}` } })).json();
    assert.equal(after.count, 2);
    assert.ok(after.messages.some((m) => m.id === id));
    assert.ok(after.messages.some((m) => m.id === viaRouter.json.id));

    // Exact replay of the pre-restart request on the restarted node -> 409.
    const replay = await fetch(`${pair.b.url}/v1/deliver`, {
      method: 'POST',
      headers: { 'content-type': 'application/json', 'x-aift-signature': first.sig },
      body: first.raw,
    });
    assert.equal(replay.status, 409);
    await replay.text();
  } finally {
    await pair.close();
  }
});

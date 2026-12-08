// Canary test: a unique token placed in the address, subject-adjacent text and
// link must reach Mox (proving it travelled the real path) and must appear in
// NO log line, process output, state file, HTTP response or error, across the
// success path and every rejection path.
import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdtempSync, readFileSync, rmSync, readdirSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { randomBytes } from 'node:crypto';
import { FetchEmailSender, signWebhook } from './fixtures/gateway/email.mjs';
import { startFakeMox, startRelay, fakeClock, close, gatewayText, FROM, BASE, SECRET } from './helpers.mjs';

test('no body logging: canary never leaves the Mox handoff', async () => {
  const canary = `canary${randomBytes(12).toString('hex')}`;
  const dir = mkdtempSync(join(tmpdir(), 'relay-canary-'));
  const captured = [];
  const origOut = process.stdout.write.bind(process.stdout);
  const origErr = process.stderr.write.bind(process.stderr);
  const origConsole = { log: console.log, error: console.error, warn: console.warn, info: console.info };
  const grab = (chunk) => { captured.push(String(chunk)); return true; };
  const mox = await startFakeMox();
  const clock = fakeClock(Date.now());
  const relay = await startRelay({ moxUrl: mox.url, clock, stateDir: dir });
  const responses = [];
  try {
    process.stdout.write = grab; process.stderr.write = grab;
    for (const k of Object.keys(origConsole)) console[k] = (...a) => captured.push(a.map(String).join(' '));

    const to = `${canary}@example.org`;
    const link = `${BASE}/login#verify-email=${canary}`;
    const body = { from: FROM, to, subject: `Confirm your AI Freedom Trust email`, text: gatewayText(link) };
    // 1. success via the real gateway sender
    const sender = new FetchEmailSender({ url: `${relay.url}/v1/send`, secret: SECRET, from: FROM, allowHttp: true });
    await sender.send(body);
    // 2. replay, spacing limit, bad signature, policy violation, Mox failure, webhook with canary in Subject/Error
    const raw = JSON.stringify(body);
    const t = Math.floor(clock.now() / 1000);
    const post = async (r, header) => {
      const res = await fetch(`${relay.url}/v1/send`, { method: 'POST', headers: { 'content-type': 'application/json', 'x-aift-signature': header }, body: r });
      responses.push(await res.text());
    };
    await post(raw, signWebhook(SECRET, t, raw));
    const raw2 = JSON.stringify({ ...body, text: `${body.text}\n` });
    await post(raw2, signWebhook(SECRET, t, raw2));
    await post(raw, signWebhook('wrong-secret-wrong-secret-wrong-secret!!', t, raw));
    const evil = JSON.stringify({ ...body, to: `x${canary}@example.org`, text: gatewayText(`https://evil.example/${canary}`) });
    await post(evil, signWebhook(SECRET, t, evil));
    mox.state.status = 500;
    const other = JSON.stringify({ ...body, to: `y${canary}@example.org` });
    await post(other, signWebhook(SECRET, t, other));
    const queue = Number(Object.keys(relay.store.state.pending)[0]);
    const hookRes = await fetch(`${relay.url}/internal/mox-webhook`, {
      method: 'POST',
      headers: { 'content-type': 'application/json', authorization: 'Bearer test-webhook-token-0123456789abcdef0123' },
      body: JSON.stringify({ Event: 'failed', Suppressing: true, QueueMsgID: queue, SMTPCode: 550, Subject: canary, Error: `550 ${to} unknown ${canary}`, Extra: { x: canary } }),
    });
    responses.push(await hookRes.text());
    responses.push(await (await fetch(`${relay.url}/healthz`)).text());
    relay.relay.sweep();
  } finally {
    process.stdout.write = origOut; process.stderr.write = origErr;
    Object.assign(console, origConsole);
    await close(mox.server, relay.server);
  }
  try {
    // It really travelled: Mox saw the canary in the To address and the body.
    assert.ok(mox.calls.some((c) => c.raw.includes(canary)), 'canary must reach the Mox handoff');
    const files = readdirSync(dir).map((f) => readFileSync(join(dir, f), 'utf8')).join('\n');
    const logs = relay.lines.join('\n');
    assert.ok(relay.lines.length >= 5, 'the relay did log events');
    for (const [where, text] of [['relay log lines', logs], ['process stdout/stderr/console', captured.join('\n')], ['state files', files], ['HTTP responses', responses.join('\n')]]) {
      assert.ok(!text.includes(canary), `canary leaked into ${where}`);
      assert.ok(!text.includes('verify-email'), `link leaked into ${where}`);
    }
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

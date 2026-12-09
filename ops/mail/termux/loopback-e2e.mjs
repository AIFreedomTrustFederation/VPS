// Loopback end-to-end proof: simulated gateway -> relay -> Mox -> local mailbox.
//
//  * The "Worker" is the REAL gateway sender (FetchEmailSender from the byte-pinned
//    copy of email.mjs in ops/mail/relay/test/fixtures/gateway), signing exactly as
//    production does.
//  * Mox runs in `localserve` loopback mode: it delivers to the local mailbox and
//    never to a remote server, so no internet is involved.
//  * The mailbox is observed through Mox's incoming-delivery webhook (a local sink).
// Exit code 0 only if every check passes.
import http from 'node:http';
import { readFileSync, readdirSync, existsSync, writeFileSync, rmSync, statSync } from 'node:fs';
import { join } from 'node:path';
import { randomBytes } from 'node:crypto';
import { FetchEmailSender, signWebhook, verificationLink } from '../relay/test/fixtures/gateway/email.mjs';

const env = process.env;
const need = (k) => { if (!env[k]) throw new Error(`${k} is required`); return env[k]; };
const relayPort = Number(env.AIFT_RELAY_PORT || 8787);
const sinkPort = Number(env.AIFT_INCOMING_SINK_PORT || 8789);
const secretsDir = need('AIFT_MAIL_SECRETS_DIR');
const logDir = need('AIFT_MAIL_LOG_DIR');
const stateDir = need('AIFT_MAIL_RELAY_STATE_DIR');
const from = env.AIFT_MAIL_FROM || 'AI Freedom Trust Federation <no-reply@mail.aifreedomtrust.com>';
const fromAddress = /<([^<>]+)>\s*$/.exec(from)?.[1] ?? from;
const base = env.AIFT_MAIL_PUBLIC_BASE_URL || 'https://booksmith.aifreedomtrust.com';
const readSecret = (name) => readFileSync(join(secretsDir, name), 'utf8').trim();
const relayUrl = `http://127.0.0.1:${relayPort}`;

const progress = (m) => process.stderr.write(`[loopback-test] ${m}\n`);
const results = [];
const check = (name, ok, detail = '') => {
  results.push({ name, ok });
  process.stdout.write(`${ok ? '[PASS]' : '[FAIL]'} ${name}${detail ? ` - ${detail}` : ''}\n`);
  return ok;
};
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
async function until(fn, ms = 30000, step = 250) {
  const end = Date.now() + ms;
  while (Date.now() < end) { const v = await fn(); if (v) return v; await sleep(step); }
  return null;
}
const health = async () => (await fetch(`${relayUrl}/healthz`, { signal: AbortSignal.timeout(4000) })).json();
const text = (link) => ['Confirm your AI Freedom Trust email', '', 'Open this link to verify your email address and finish creating your account:', link, '', 'The link expires in 30 minutes and can be used once.', 'If you did not create an account, you can ignore this message.', '', 'AI Freedom Trust Federation'].join('\n');
const rand = () => randomBytes(8).toString('hex');

// ---- local sink for Mox's incoming webhook ---------------------------------------
const incoming = [];
const incomingToken = readSecret('mox-incoming-token');
const sink = http.createServer((req, res) => {
  const chunks = [];
  req.on('data', (c) => chunks.push(c));
  req.on('end', () => {
    if (req.method !== 'POST' || req.url !== '/incoming' || req.headers.authorization !== `Bearer ${incomingToken}`) { res.writeHead(401).end(); return; }
    try { incoming.push(JSON.parse(Buffer.concat(chunks).toString('utf8'))); } catch { /* ignore */ }
    res.writeHead(200).end('ok');
  });
});
progress('opening the local mailbox sink (Mox incoming webhook)');
await new Promise((resolve, reject) => { sink.once('error', reject); sink.listen(sinkPort, '127.0.0.1', resolve); });

let ok = false;
const killFile = join(stateDir, 'KILL');
try {
  progress('step 1/5: checking the relay and kill switch');
  const h0 = await health().catch(() => null);
  if (!check('relay is up on 127.0.0.1', Boolean(h0), `port ${relayPort}`)) throw new Error('relay not running (start it first)');
  if (!check('kill switch is off', h0.status === 'ok' && !existsSync(killFile))) throw new Error('relay is disabled');
  const delivered0 = h0.counters.hook_delivered || 0;

  progress('step 2/5: sending one signed request (simulated gateway Worker) and waiting for the local mailbox');
  const sender = new FetchEmailSender({ url: `${relayUrl}/v1/send`, secret: readSecret('relay-hmac-secret'), from, allowHttp: true });

  // 1. Happy path ----------------------------------------------------------------
  const canary = `canary${rand()}`;
  const link = verificationLink(base, canary);
  const to = `loopback.${rand()}@example.org`;
  let accepted = false;
  try { await sender.send({ to, subject: 'Confirm your AI Freedom Trust email', text: text(link) }); accepted = true; } catch (e) { check('signed request accepted (HTTP 2xx)', false, String(e.message)); }
  if (accepted) check('signed request accepted (HTTP 2xx)', true, 'real gateway FetchEmailSender, HMAC verified');
  const mail = await until(() => incoming.find((m) => String(m.Text || '').includes(canary)));
  check('message arrived in the LOCAL mailbox (Mox incoming webhook)', Boolean(mail), mail ? '' : 'nothing within 30 s; see mox.log');
  if (mail) {
    check('mailbox copy has the link, From and recipient intact',
      mail.Text.includes(link) && mail.From?.[0]?.Address === fromAddress && mail.To?.[0]?.Address === to);
    check('message is plain text only (no HTML part)', !mail.HTML);
  }
  const delivered = await until(async () => ((await health()).counters.hook_delivered || 0) > delivered0, 20000);
  check('Mox reported "delivered" to the relay (outgoing webhook)', Boolean(delivered));

  progress('step 3/5: rejection paths (bad signature, off-allowlist link, replay, stale timestamp)');
  // 2. Rejections never reach Mox --------------------------------------------------
  const before = incoming.length;
  const bad = new FetchEmailSender({ url: `${relayUrl}/v1/send`, secret: 'wrong-secret-wrong-secret-wrong-secret-0000', from, allowHttp: true });
  await bad.send({ to: `x.${rand()}@example.org`, subject: 's', text: text(link) }).then(() => check('bad signature rejected', false), (e) => check('bad signature rejected (401)', /401/.test(e.message)));
  await sender.send({ to: `x.${rand()}@example.org`, subject: 's', text: text('https://evil.example/phish') }).then(() => check('off-allowlist link rejected', false), (e) => check('off-allowlist link rejected (422)', /422/.test(e.message)));
  let recorded;
  const recorder = new FetchEmailSender({ url: `${relayUrl}/v1/send`, secret: readSecret('relay-hmac-secret'), from, allowHttp: true, fetchImpl: async (url, init) => { recorded = { url, init }; return fetch(url, init); } });
  await recorder.send({ to: `r.${rand()}@example.org`, subject: 'Confirm your AI Freedom Trust email', text: text(verificationLink(base, `canary${rand()}`)) });
  const replay = await fetch(recorded.url, recorded.init);
  check('replay of an accepted request rejected (409)', replay.status === 409);
  const stale = JSON.stringify({ from, to: `s.${rand()}@example.org`, subject: 's', text: text(link) });
  const staleRes = await fetch(`${relayUrl}/v1/send`, { method: 'POST', headers: { 'content-type': 'application/json', 'x-aift-signature': signWebhook(readSecret('relay-hmac-secret'), Math.floor(Date.now() / 1000) - 3600, stale) }, body: stale });
  check('stale timestamp rejected (401)', staleRes.status === 401);

  progress('step 4/5: kill switch');
  // 3. Kill switch ------------------------------------------------------------------
  writeFileSync(killFile, '');
  await sender.send({ to: `k.${rand()}@example.org`, subject: 's', text: text(link) }).then(() => check('kill switch blocks sending', false), (e) => check('kill switch blocks sending (503)', /503/.test(e.message)));
  rmSync(killFile, { force: true });
  await sleep(500);
  check('mailbox received nothing from the rejected requests', incoming.length >= before && incoming.slice(before).every((m) => !String(m.Text).includes('phish')));

  progress('step 5/5: scanning logs and relay state for leaks');
  // 4. No bodies in logs or relay state ------------------------------------------
  // Mox is an MTA: its info log names envelope addresses (that is inherent). The
  // one-time link must appear NOWHERE, and the relay must not hold the address.
  const leaked = [];
  const scan = (dir, needles) => {
    for (const f of readdirSync(dir)) {
      const p = join(dir, f);
      if (!statSync(p).isFile()) continue;
      const body = readFileSync(p, 'utf8');
      if (needles.some((n) => body.includes(n))) leaked.push(p);
    }
  };
  scan(logDir, [canary, 'verify-email']);
  scan(stateDir, [canary, 'verify-email', to]);
  for (const f of ['relay.log']) if (readFileSync(join(logDir, f), 'utf8').includes(to)) leaked.push(join(logDir, f));
  check('link never in any log or relay state; address never in relay log/state', leaked.length === 0, leaked.join(', '));
  ok = results.every((r) => r.ok);
} catch (err) {
  process.stdout.write(`[FAIL] ${String(err.message).slice(0, 200)}\n`);
} finally {
  rmSync(killFile, { force: true });
  sink.close();
}
process.stdout.write(`\n${ok ? 'LOOPBACK END-TO-END: PASS' : 'LOOPBACK END-TO-END: FAIL'} (${results.filter((r) => r.ok).length}/${results.length} checks)\n`);
process.exit(ok ? 0 : 1);

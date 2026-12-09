import test from 'node:test';
import assert from 'node:assert/strict';
import net from 'node:net';
import {
  classifyIp, parseV6, reverseName, assessCgnat, decide, connectSmtp, runPreflight, render,
  VERDICT_OK, VERDICT_DEV,
} from '../preflight.mjs';

const HOST = 'mail.aifreedomtrust.com';
const good = {
  connectSmtp: async () => ({ state: 'open', banner: '220 mx.google.com ESMTP', ms: 40 }),
  fetchPublicIps: async () => ['93.184.216.77'],
  reverseDns: async () => [HOST],
  forwardDns: async () => ['93.184.216.77'],
  localAddresses: async () => ['93.184.216.77'],
  wifiConnected: async () => true,
};
const run = (over = {}, env = {}) => runPreflight({ deps: { ...good, ...over }, env, now: () => new Date('2026-12-08T23:33:00Z') });

test('classifyIp: ranges that matter for mail and CGNAT', () => {
  const k = (ip) => classifyIp(ip).kind;
  assert.equal(k('93.184.216.34'), 'global');
  assert.equal(k('100.64.0.1'), 'cgnat');
  assert.equal(k('100.127.255.254'), 'cgnat');
  assert.equal(k('100.128.0.1'), 'global');
  assert.equal(k('10.1.2.3'), 'private');
  assert.equal(k('172.16.0.9'), 'private');
  assert.equal(k('172.32.0.9'), 'global');
  assert.equal(k('192.168.1.5'), 'private');
  assert.equal(k('127.0.0.1'), 'loopback');
  assert.equal(k('169.254.1.1'), 'linklocal');
  assert.equal(k('2606:4700:4700::1111'), 'global');
  assert.equal(k('fe80::1'), 'linklocal');
  assert.equal(k('fd00::1'), 'private');
  assert.equal(k('::1'), 'loopback');
  assert.equal(k('2001:db8::1'), 'reserved');
  assert.equal(k('nonsense'), 'invalid');
  assert.equal(k('999.1.1.1'), 'invalid');
  assert.ok(parseV6('::ffff:1.2.3.4') === null || Array.isArray(parseV6('::ffff:1.2.3.4')));
});

test('reverseName builds in-addr.arpa and ip6.arpa names', () => {
  assert.equal(reverseName('93.184.216.77'), '77.216.184.93.in-addr.arpa');
  assert.equal(reverseName('2001:db8::1').endsWith('.ip6.arpa'), true);
  assert.equal(reverseName('2001:db8::1').split('.').length, 32 + 2);
});

test('assessCgnat: public address in CGNAT/private space is CGNAT', () => {
  assert.equal(assessCgnat({ publicIps: ['100.70.1.1'] }).status, 'cgnat');
  assert.equal(assessCgnat({ publicIps: ['10.0.0.8'] }).status, 'cgnat');
});
test('assessCgnat: 100.64/10 or 192.0.0.0/29 local address is CGNAT', () => {
  assert.equal(assessCgnat({ publicIps: ['93.184.216.1'], locals: ['100.90.1.2'] }).status, 'cgnat');
  assert.equal(assessCgnat({ publicIps: ['93.184.216.1'], locals: ['192.0.0.4'] }).status, 'cgnat');
});
test('assessCgnat: private local + public differs: mobile data is CGNAT, Wi-Fi is plain NAT', () => {
  assert.equal(assessCgnat({ publicIps: ['93.184.216.1'], locals: ['10.20.30.40'], wifiConnected: false }).status, 'cgnat');
  assert.equal(assessCgnat({ publicIps: ['93.184.216.1'], locals: ['192.168.1.20'], wifiConnected: true }).status, 'nat');
  assert.equal(assessCgnat({ publicIps: ['93.184.216.1'], locals: ['192.168.1.20'], wifiConnected: null }).status, 'nat');
});
test('assessCgnat: public address held locally is direct; unreadable interfaces are unknown', () => {
  assert.equal(assessCgnat({ publicIps: ['93.184.216.1'], locals: ['93.184.216.1'] }).status, 'direct');
  assert.equal(assessCgnat({ publicIps: ['93.184.216.1'], locals: [] }).status, 'unknown');
});

test('verdict: everything good -> CAN DELIVER DIRECTLY (with the Android port-25 note)', async () => {
  const r = await run();
  assert.equal(r.verdict, VERDICT_OK);
  assert.deepEqual(r.reasons, []);
  assert.ok(r.warnings.some((w) => /cannot bind port 25/.test(w)));
  assert.equal(r.checkedAt, '2026-12-08T23:33:00.000Z');
});

test('verdict: outbound 25 blocked -> DEV/TEST NODE ONLY, for every blocked state', async () => {
  for (const state of ['timeout', 'refused', 'unreachable', 'no_banner', 'unexpected_banner']) {
    const r = await run({ connectSmtp: async () => ({ state, ms: 1 }) });
    assert.equal(r.verdict, VERDICT_DEV, state);
    assert.ok(r.reasons.some((x) => x.includes(state)));
  }
});

test('verdict: CGNAT -> dev/test even when port 25 is open and PTR is right', async () => {
  const r = await run({ fetchPublicIps: async () => ['100.80.1.1'], localAddresses: async () => ['100.80.1.1'] });
  assert.equal(r.verdict, VERDICT_DEV);
  assert.ok(r.reasons.some((x) => /carrier-grade NAT|not a global address/.test(x)));
});

test('verdict: mobile data (private local address, Wi-Fi off) -> dev/test', async () => {
  const r = await run({ localAddresses: async () => ['10.55.1.9'], wifiConnected: async () => false });
  assert.equal(r.verdict, VERDICT_DEV);
});

test('verdict: PTR missing, wrong, or not forward-confirmed -> dev/test', async () => {
  assert.equal((await run({ reverseDns: async () => [] })).verdict, VERDICT_DEV);
  assert.equal((await run({ reverseDns: async () => ['dyn-77.isp.example'] })).verdict, VERDICT_DEV);
  const r = await run({ forwardDns: async () => ['93.184.216.99'] });
  assert.equal(r.verdict, VERDICT_DEV);
  assert.ok(r.reasons.some((x) => /does not resolve back/.test(x)));
});

test('verdict: no public IP detected -> dev/test; PTR compared case-insensitively; hostname overridable', async () => {
  assert.equal((await run({ fetchPublicIps: async () => [] })).verdict, VERDICT_DEV);
  assert.equal((await run({ reverseDns: async () => ['MAIL.AifreedomTrust.com'] })).verdict, VERDICT_OK);
  const r = await run({ reverseDns: async () => ['smtp.example.net'], forwardDns: async () => ['93.184.216.77'] }, { AIFT_MAIL_HOSTNAME: 'smtp.example.net' });
  assert.equal(r.verdict, VERDICT_OK);
});

test('a NAT router is a warning, not a refusal (outbound mail still works)', async () => {
  const r = await run({ localAddresses: async () => ['192.168.1.20'], wifiConnected: async () => true });
  assert.equal(r.cgnat.status, 'nat');
  assert.equal(r.verdict, VERDICT_OK);
  assert.ok(r.warnings.some((w) => /NAT router/.test(w)));
});

test('decide is pure and tolerates a dual-stack host with one bad address', () => {
  const d = decide({
    smtp: { state: 'open' }, publicIps: ['93.184.216.1', '10.0.0.1'], cgnat: { status: 'direct', evidence: [] },
    ptr: [{ ip: '93.184.216.1', names: [HOST], forwardConfirmed: true }], expectedHost: HOST,
  });
  assert.equal(d.verdict, VERDICT_DEV);
});

test('render prints a clear verdict line for both outcomes', async () => {
  const ok = render(await run());
  assert.match(ok, /VERDICT: CAN DELIVER DIRECTLY/);
  const dev = render(await run({ connectSmtp: async () => ({ state: 'timeout', ms: 8000 }) }));
  assert.match(dev, /VERDICT: DEV\/TEST NODE ONLY/);
  assert.match(dev, /outbound port 25/);
  assert.match(dev, /loopback/);
});

test('connectSmtp reads the 220 banner and writes ONLY "QUIT" (no mail is ever sent)', async () => {
  const received = [];
  const server = net.createServer((s) => {
    s.write('220 test.invalid ESMTP ready\r\n');
    s.on('data', (d) => received.push(d.toString('latin1')));
  });
  await new Promise((r) => server.listen(0, '127.0.0.1', r));
  try {
    const res = await connectSmtp('127.0.0.1', server.address().port, 3000);
    assert.equal(res.state, 'open');
    await new Promise((r) => setTimeout(r, 100));
    const wire = received.join('');
    assert.equal(wire, 'QUIT\r\n');
    assert.doesNotMatch(wire, /HELO|EHLO|MAIL|RCPT|DATA/i);
  } finally { server.close(); }
});

test('connectSmtp: non-SMTP banner, silent server (timeout) and refused port', async () => {
  const mk = (fn) => new Promise((resolve) => { const s = net.createServer(fn); s.listen(0, '127.0.0.1', () => resolve(s)); });
  const web = await mk((s) => s.write('HTTP/1.1 400 Bad Request\r\n\r\n'));
  const silent = await mk(() => {});
  try {
    assert.equal((await connectSmtp('127.0.0.1', web.address().port, 2000)).state, 'unexpected_banner');
    assert.equal((await connectSmtp('127.0.0.1', silent.address().port, 300)).state, 'no_banner');
  } finally { web.close(); silent.close(); }
  const probe = await mk(() => {});
  const port = probe.address().port;
  await new Promise((r) => probe.close(r));
  assert.equal((await connectSmtp('127.0.0.1', port, 2000)).state, 'refused');
});

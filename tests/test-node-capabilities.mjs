import test from 'node:test';
import assert from 'node:assert/strict';
import { parseMeminfo, onPath, probe, render, redact, assess, forJson } from '../scripts/aift-node-capabilities.mjs';

const GIB = 1024 ** 3;
const MEMINFO = 'MemTotal:        7864320 kB\nMemFree:          512000 kB\nMemAvailable:    3145728 kB\nSwapTotal:       2097152 kB\nSwapFree:        2097152 kB\n';

function fakeDeps(over = {}) {
  const bins = new Set(over.bins || []);
  return {
    meminfo: () => MEMINFO,
    cpuinfo: () => '',
    userNamespaces: () => '0\n',
    kvm: () => 'absent',
    cgroupV2: () => false,
    statfs: (d) => (d.endsWith('shared') ? { path: d, total: 100 * GIB, free: 40 * GIB } : { path: d, total: 50 * GIB, free: 12 * GIB }),
    exists: (f) => bins.has(f.split('/').pop()),
    getprop: async (n) => (n.endsWith('release') ? '14' : '34'),
    canListen: async () => ({ ok: true }),
    fetchPublicIps: async () => ['203.0.113.9'],
    localAddresses: async () => ['100.72.10.5'],
    wifiConnected: async () => false,
    ...over.deps,
  };
}
const TERMUX_ENV = { PREFIX: '/data/data/com.termux/files/usr', HOME: '/data/data/com.termux/files/home', PATH: '/data/data/com.termux/files/usr/bin' };
const now = () => new Date('2026-12-23T00:00:00Z');

test('parseMeminfo reads kB fields as bytes', () => {
  const m = parseMeminfo(MEMINFO);
  assert.equal(m.total, 7864320 * 1024);
  assert.equal(m.available, 3145728 * 1024);
  assert.equal(m.swapTotal, 2097152 * 1024);
  assert.deepEqual(parseMeminfo(''), { total: null, available: null, swapTotal: null, swapFree: null });
});

test('onPath checks each PATH entry without executing', () => {
  const seen = [];
  assert.equal(onPath('proot', '/a:/b', (f) => { seen.push(f); return f === '/b/proot'; }), true);
  assert.deepEqual(seen, ['/a/proot', '/b/proot']);
  assert.equal(onPath('proot', '', () => true), false);
});

test('Termux phone on mobile data: carrier NAT, no KVM, user-space isolation only', async () => {
  const r = await probe({ deps: fakeDeps({ bins: ['proot', 'proot-distro', 'termux-wake-lock'] }), env: TERMUX_ENV, now });
  assert.equal(r.platform.termux, true);
  assert.equal(r.platform.androidRelease, '14');
  assert.equal(r.network.cgnat.status, 'cgnat');
  assert.deepEqual(r.tools.isolation, ['proot', 'proot-distro']);
  assert.equal(r.isolation.userNamespaces, 'disabled');
  assert.deepEqual(r.storage.map((s) => s.label), ['home', 'shared']);
  assert.ok(r.assessment.can.some((x) => x.startsWith('storage contributor (40.0 GiB free)')));
  assert.ok(r.assessment.can.some((x) => x.startsWith('small compute')));
  assert.ok(r.assessment.cannot.some((x) => x.includes('carrier-grade NAT')));
  assert.ok(r.assessment.cannot.some((x) => x.includes('/dev/kvm absent') && x.includes('proot')));
  assert.equal(r.network.inbound.startsWith('not tested'), true);
});

test('host with a global address and usable KVM is a relay and VM candidate', async () => {
  const deps = fakeDeps({ deps: { kvm: () => 'usable', fetchPublicIps: async () => ['8.8.4.4'], localAddresses: async () => ['8.8.4.4'], wifiConnected: async () => null } });
  const r = await probe({ deps, env: { HOME: '/root', PATH: '' }, now });
  assert.equal(r.network.cgnat.status, 'direct');
  assert.ok(r.assessment.can.some((x) => x.startsWith('hardware-isolated VMs')));
  assert.ok(r.assessment.can.some((x) => x.startsWith('candidate for public ingress or relay')));
});

test('offline mode makes no public lookup and says so', async () => {
  let called = false;
  const deps = fakeDeps({ deps: { fetchPublicIps: async () => { called = true; return []; } } });
  const r = await probe({ deps, env: TERMUX_ENV, offline: true, now });
  assert.equal(called, false);
  assert.equal(r.network.cgnat.status, 'not-checked');
  assert.ok(r.assessment.cannot.some((x) => x.includes('not checked (--offline)')));
});

test('unknown reachability is not reported as NAT', () => {
  const r = { storage: [], memory: { available: 0 }, cpu: { count: 1 }, isolation: { kvm: 'absent', root: false }, tools: { isolation: [] }, network: { cgnat: { status: 'unknown' }, publicAddressKinds: [], ipv6Global: false } };
  const a = assess(r);
  assert.ok(a.cannot.some((x) => x.includes('reachability unknown')));
  assert.ok(!a.cannot.some((x) => x.includes('carrier-grade')));
});

test('rendered output hides addresses unless asked', async () => {
  const r = await probe({ deps: fakeDeps(), env: TERMUX_ENV, now });
  const plain = render(r);
  assert.ok(!plain.includes('100.72.10.5') && !plain.includes('203.0.113.9'));
  assert.ok(plain.includes('NAT status CGNAT'));
  const shown = render(r, { showAddresses: true });
  assert.ok(shown.includes('100.72.10.5'));
});

test('redact removes IPv4 and IPv6 literals', () => {
  assert.equal(redact('local 100.64.1.2 and 2001:db8::1 here'), 'local [address] and [address] here');
});

const IP_LITERAL = /\b\d{1,3}(?:\.\d{1,3}){3}\b|\b[0-9a-f]{1,4}(?::[0-9a-f]{0,4}){2,7}\b/i;

test('JSON output has no address literals unless asked', async () => {
  const cases = [
    { locals: ['100.72.10.5'], publicIps: ['8.8.4.4'], marker: '100.72.10.5' }, // carrier NAT range
    { locals: ['192.168.1.20'], publicIps: ['8.8.4.4'], marker: '192.168.1.20' }, // NAT router
    { locals: ['fd00::5'], publicIps: ['100.64.3.3'], marker: '100.64.3.3' }, // shared public address
  ];
  for (const { locals, publicIps, marker } of cases) {
    const deps = fakeDeps({ deps: { localAddresses: async () => locals, fetchPublicIps: async () => publicIps } });
    const r = await probe({ deps, env: TERMUX_ENV, now });
    assert.ok(r.network.cgnat.evidence.some((e) => e.includes(marker)), `fixture evidence embeds ${marker}`);
    const safe = JSON.stringify(forJson(r));
    assert.ok(!IP_LITERAL.test(safe), `address leaked: ${safe.match(IP_LITERAL)}`);
    assert.equal(forJson(r).addresses, undefined);
    assert.ok(JSON.stringify(forJson(r, { showAddresses: true })).includes(marker));
  }
  const original = await probe({ deps: fakeDeps(), env: TERMUX_ENV, now });
  forJson(original);
  assert.ok(original.addresses, 'forJson does not mutate the probe result');
});

import net from 'node:net';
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

test('redact covers the IPv6 forms a word-boundary pattern misses', () => {
  const cases = {
    '::1': '[address]',
    '[::1]': '[address]',
    '::fd00:1': '[address]',
    'fd00::': '[address]',
    '2001:db8::': '[address]',
    'fd12:3456::': '[address]',
    '::ffff:192.0.2.1': '[address]',
    '2001:db8::192.0.2.1': '[address]',
    'fe80::1%eth0': '[address]',
    'fe80::a%wlan0 up': '[address] up',
    '[2001:db8::1]:443': '[address]:443',
    'public address fd00:: is in a shared/private range': 'public address [address] is in a shared/private range',
    'reached 10.0.0.1.': 'reached [address].',
  };
  for (const [input, want] of Object.entries(cases)) assert.equal(redact(input), want, input);
  // Look-alikes that are not addresses stay as they are.
  for (const keep of ['at 12:30 today', 'version 1.2.3', 'abc:def', '999.1.1.1']) assert.equal(redact(keep), keep);
});

test('redact covers addresses glued to a port or a label', () => {
  const cases = {
    'ssh 10.0.0.1:22 open': 'ssh [address]:22 open',
    'ip:192.168.0.1': 'ip:[address]',
    'abc:10.0.0.1': 'abc:[address]',
    'dst:10.0.0.1:443.': 'dst:[address]:443.',
    'listening on [fe80::1]:8080': 'listening on [address]:8080',
    'listening on [::1]:22.': 'listening on [address]:22.',
    'peer [fe80::1%wlan0]:22': 'peer [address]:22',
  };
  for (const [input, want] of Object.entries(cases)) assert.equal(redact(input), want, input);
  for (const keep of ['at 12:30:45 today', 'build 1.2.3:4', 'abc:def:12', '999.1.1.1:22']) assert.equal(redact(keep), keep);
});

test('redact covers IPv6 after a label and a mapped address with a port', () => {
  const cases = {
    'addr:fd00::': 'addr:[address]',
    'ip:fd00::1': 'ip:[address]',
    'peer:fe80::1': 'peer:[address]',
    'ip:::1': 'ip:[address]',
    'ip:::ffff:192.0.2.1': 'ip:[address]',
    'addr:fd00::.': 'addr:[address].',
    'ip:2001:db8::1': 'ip:[address]',
    'mapped ::ffff:192.168.0.1:22 open': 'mapped [address]:22 open',
    'http://192.0.2.1:80': 'http://[address]:80',
    'prefix 192.0.2.1:443 and ::ffff:192.0.2.1': 'prefix [address]:443 and [address]',
  };
  for (const [input, want] of Object.entries(cases)) assert.equal(redact(input), want, input);
  for (const keep of ['at 12:30:45 today', 'build 1.2.3:4', 'abc:def', 'ip:999.1.1.1:22']) assert.equal(redact(keep), keep);
});

// IPv4 leak check that splits on every character outside digits and dots, so
// it also sees an IPv4 address that a colon joins to a port or a label.
function leakedIPv4(text) {
  for (const raw of String(text).split(/[^0-9.]+/)) {
    let t = raw;
    for (let i = 0; i < 3 && t; i++) {
      if (net.isIPv4(t)) return t;
      t = t.replace(/\.$/, '');
    }
  }
  return null;
}

test('evidence with an address and a port leaks no IPv4 in text or JSON', async () => {
  const deps = fakeDeps({ deps: { localAddresses: async () => ['192.168.1.20'], fetchPublicIps: async () => ['100.64.3.3'] } });
  const r = await probe({ deps, env: TERMUX_ENV, now });
  r.network.cgnat.evidence.push('upnp gateway 192.168.1.1:5000 replied', 'via ip:100.64.3.3');
  assert.equal(leakedIPv4(JSON.stringify(forJson(r))), null);
  assert.equal(leakedIPv4(render(r)), null);
});

// Independent leak detector: cut out candidate tokens and ask net.isIP, so it
// does not share the blind spots of the redaction pattern it is checking.
function leakedAddress(text) {
  for (const raw of String(text).split(/[^0-9a-fA-F:.%\[\]]+/)) {
    let t = raw.replace(/^\[/, '').replace(/\]$/, '').split('%')[0];
    for (let i = 0; i < 3 && t; i++) {
      if (net.isIP(t)) return t;
      t = t.replace(/[.:]$/, '');
    }
  }
  return null;
}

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
    assert.equal(leakedAddress(safe), null, `address leaked in ${safe}`);
    assert.equal(forJson(r).addresses, undefined);
    assert.ok(JSON.stringify(forJson(r, { showAddresses: true })).includes(marker));
  }
  const original = await probe({ deps: fakeDeps(), env: TERMUX_ENV, now });
  forJson(original);
  assert.ok(original.addresses, 'forJson does not mutate the probe result');
});

test('a public lookup that returns a bare ULA is redacted in text and JSON', async () => {
  const deps = fakeDeps({ deps: { localAddresses: async () => ['192.168.1.20'], fetchPublicIps: async () => ['fd00::'] } });
  const r = await probe({ deps, env: TERMUX_ENV, now });
  assert.ok(r.network.cgnat.evidence.some((e) => e.includes('fd00::')), 'fixture evidence embeds fd00::');
  assert.equal(leakedAddress(JSON.stringify(forJson(r))), null);
  assert.equal(leakedAddress(render(r)), null);
});

test('shared JSON drops storage paths but keeps sizes', async () => {
  const r = await probe({ deps: fakeDeps(), env: TERMUX_ENV, now });
  assert.ok(r.storage.every((s) => s.path), 'probe result keeps paths locally');
  const safe = forJson(r);
  assert.ok(safe.storage.length > 0);
  for (const s of safe.storage) {
    assert.equal(s.path, undefined);
    assert.equal(typeof s.free, 'number');
    assert.ok(s.label);
  }
  assert.ok(forJson(r, { showAddresses: true }).storage.every((s) => s.path));
});

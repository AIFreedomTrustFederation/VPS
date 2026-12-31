#!/usr/bin/env node
// Read-only capability probe for a Federation node (Termux phone or any host).
//
// Acceptance step 1 of AIFT-OS docs/FRACTAL-SOVEREIGN-CLOUD.md: inventory what a
// node can actually contribute (memory, storage, CPU, isolation, network
// reachability, carrier-grade NAT) before any scheduling or relay work.
//
// It changes nothing: no installs, no writes (unless AIFT_CAPABILITY_OUT is set,
// then one 0600 JSON file), no root, no listening sockets left open. The only
// network calls are the public-IP lookups the mail preflight already uses; pass
// --offline to skip them. Addresses are hidden unless --show-addresses is given,
// so the output can be pasted into a ledger comment.
import fs from 'node:fs';
import net from 'node:net';
import os from 'node:os';
import path from 'node:path';
import { execFile } from 'node:child_process';
import {
  classifyIp, assessCgnat, fetchPublicIps, localAddresses, wifiConnected,
} from '../ops/mail/termux/preflight.mjs';

const GIB = 1024 ** 3;

// Tools whose presence changes what a node can offer. Looked up on PATH only;
// nothing is executed.
export const TOOLS = {
  isolation: ['proot', 'proot-distro', 'unshare', 'bwrap', 'docker', 'podman', 'lxc'],
  virtualization: ['qemu-system-aarch64', 'qemu-system-x86_64', 'crosvm'],
  network: ['wg', 'wireguard-go', 'ip', 'ssh', 'sshd'],
  storage: ['rsync', 'rclone'],
  runtime: ['node', 'python3', 'go', 'git'],
  termux: ['termux-wake-lock', 'termux-wifi-connectioninfo', 'termux-battery-status'],
};

export function parseMeminfo(text) {
  const kb = (key) => {
    const m = new RegExp(`^${key}:\\s+(\\d+)\\s+kB`, 'm').exec(String(text || ''));
    return m ? Number(m[1]) * 1024 : null;
  };
  return { total: kb('MemTotal'), available: kb('MemAvailable'), swapTotal: kb('SwapTotal'), swapFree: kb('SwapFree') };
}

export function onPath(name, envPath, exists) {
  for (const dir of String(envPath || '').split(path.delimiter)) {
    if (dir && exists(path.join(dir, name))) return true;
  }
  return false;
}

function readText(file) {
  try { return fs.readFileSync(file, 'utf8'); } catch { return null; }
}

function isExecutable(file) {
  try { fs.accessSync(file, fs.constants.X_OK); return fs.statSync(file).isFile(); } catch { return false; }
}

function statfs(dir) {
  try {
    const s = fs.statfsSync(dir);
    return { path: dir, total: s.blocks * s.bsize, free: s.bavail * s.bsize };
  } catch { return null; }
}

function getprop(name) {
  return new Promise((resolve) => {
    execFile('getprop', [name], { timeout: 3000 }, (err, out) => resolve(err ? null : String(out).trim() || null));
  });
}

// Binds an ephemeral port on all interfaces and closes it at once.
export function canListen(host = '0.0.0.0') {
  return new Promise((resolve) => {
    const srv = net.createServer();
    srv.once('error', (e) => resolve({ ok: false, error: e.code || 'error' }));
    srv.listen(0, host, () => srv.close(() => resolve({ ok: true })));
  });
}

export const realDeps = {
  meminfo: () => readText('/proc/meminfo'),
  cpuinfo: () => readText('/proc/cpuinfo'),
  userNamespaces: () => readText('/proc/sys/user/max_user_namespaces'),
  kvm: () => {
    if (!fs.existsSync('/dev/kvm')) return 'absent';
    try { fs.accessSync('/dev/kvm', fs.constants.R_OK | fs.constants.W_OK); return 'usable'; } catch { return 'present-no-access'; }
  },
  cgroupV2: () => fs.existsSync('/sys/fs/cgroup/cgroup.controllers'),
  statfs,
  exists: isExecutable,
  getprop,
  canListen,
  fetchPublicIps,
  localAddresses,
  wifiConnected,
};

export async function probe({ deps = realDeps, env = process.env, offline = false, now = () => new Date() } = {}) {
  const termux = String(env.PREFIX || '').includes('com.termux');
  const [androidRelease, androidSdk] = termux ? await Promise.all([deps.getprop('ro.build.version.release'), deps.getprop('ro.build.version.sdk')]) : [null, null];

  const mem = parseMeminfo(deps.meminfo());
  if (mem.total === null) mem.total = os.totalmem();
  if (mem.available === null) mem.available = os.freemem();

  const cpus = os.cpus() || [];
  const home = env.HOME || os.homedir();
  const storage = [['home', home], ['shared', path.join(home, 'storage', 'shared')]]
    .map(([label, d]) => { const s = deps.statfs(d); return s ? { label, ...s } : null; })
    .filter(Boolean);

  const tools = {};
  for (const [group, names] of Object.entries(TOOLS)) {
    tools[group] = names.filter((n) => onPath(n, env.PATH, deps.exists));
  }

  const nsText = deps.userNamespaces();
  const userNamespaces = nsText === null ? 'unknown' : Number(nsText.trim()) > 0 ? 'enabled' : 'disabled';
  const uid = typeof process.getuid === 'function' ? process.getuid() : null;

  const [listen, locals, wifi, publicIps] = await Promise.all([
    deps.canListen(),
    deps.localAddresses(),
    deps.wifiConnected(),
    offline ? Promise.resolve([]) : deps.fetchPublicIps(),
  ]);
  const cgnat = offline ? { status: 'not-checked', evidence: ['--offline'] } : assessCgnat({ publicIps, locals, wifiConnected: wifi });
  const localKinds = locals.map((a) => classifyIp(a)).filter((c) => c.kind !== 'linklocal' && c.kind !== 'loopback');
  const publicKinds = publicIps.map((a) => classifyIp(a));

  const result = {
    checkedAt: now().toISOString(),
    platform: { os: process.platform, arch: process.arch, kernel: os.release(), termux, androidRelease, androidSdk, node: process.version },
    cpu: { count: cpus.length, model: cpus[0] ? cpus[0].model : null },
    memory: mem,
    storage,
    isolation: { kvm: deps.kvm(), userNamespaces, cgroupV2: deps.cgroupV2(), root: uid === 0 },
    tools,
    network: {
      listenEphemeral: listen,
      privilegedPorts: uid === 0 ? 'root' : 'unavailable without root (ports below 1024)',
      wifiConnected: wifi,
      localAddressKinds: localKinds,
      publicAddressKinds: publicKinds,
      ipv6Global: localKinds.some((c) => c.family === 6 && c.kind === 'global'),
      cgnat,
      inbound: 'not tested: needs a second Federation node to connect in',
    },
    addresses: { locals, publicIps },
  };
  result.assessment = assess(result);
  return result;
}

// Plain observations about what this node could contribute. Not acceptance.
export function assess(r) {
  const can = [];
  const cannot = [];
  const freeStorage = Math.max(0, ...r.storage.map((s) => s.free));
  if (freeStorage >= 5 * GIB) can.push(`storage contributor (${(freeStorage / GIB).toFixed(1)} GiB free)`);
  else cannot.push(`storage contributor: under 5 GiB free (${(freeStorage / GIB).toFixed(1)} GiB)`);
  if (r.memory.available >= 1 * GIB && r.cpu.count >= 2) can.push('small compute workloads (at least 1 GiB available memory, 2+ cores)');
  else cannot.push('compute workloads: under 1 GiB available memory or fewer than 2 cores');
  if (r.isolation.kvm === 'usable') can.push('hardware-isolated VMs (/dev/kvm usable)');
  else if (r.tools.isolation.length) cannot.push(`hardware-isolated VMs: /dev/kvm ${r.isolation.kvm}; only user-space isolation available (${r.tools.isolation.join(', ')}), which is weaker than VM isolation for untrusted tenants`);
  else cannot.push(`hardware-isolated VMs: /dev/kvm ${r.isolation.kvm}, and no user-space isolation tool found`);
  const st = r.network.cgnat.status;
  if (st === 'direct' && r.network.publicAddressKinds.some((c) => c.kind === 'global')) can.push('candidate for public ingress or relay (holds a global address; inbound still untested)');
  else if (st === 'cgnat') cannot.push('public ingress or relay: behind carrier-grade NAT; outbound-only peer that needs a relay');
  else if (st === 'nat') cannot.push('public ingress or relay: behind a NAT router; needs a port forward or a relay');
  else cannot.push(`public ingress or relay: ${st === 'not-checked' ? 'not checked (--offline)' : 'reachability unknown (public address lookup failed or interfaces unreadable)'}`);
  if (r.network.ipv6Global) can.push('global IPv6 address present (may allow inbound if the carrier permits it; untested)');
  if (!r.isolation.root) cannot.push('ports below 1024 (web 80/443, mail 25) without root');
  return { can, cannot };
}

const gib = (n) => (n === null || n === undefined ? 'unknown' : `${(n / GIB).toFixed(1)} GiB`);

export function render(r, { showAddresses = false } = {}) {
  const L = [];
  L.push('AIFT node capability probe (read-only; nothing installed or changed)');
  L.push(`checked: ${r.checkedAt}`);
  const p = r.platform;
  L.push(`platform: ${p.os}/${p.arch}, kernel ${p.kernel}${p.termux ? `, Termux${p.androidRelease ? `, Android ${p.androidRelease} (SDK ${p.androidSdk})` : ''}` : ''}, Node ${p.node}`);
  L.push(`cpu: ${r.cpu.count} cores${r.cpu.model ? ` (${r.cpu.model})` : ''}`);
  L.push(`memory: ${gib(r.memory.total)} total, ${gib(r.memory.available)} available, swap ${gib(r.memory.swapTotal)}`);
  for (const s of r.storage) L.push(`storage ${s.label}: ${gib(s.free)} free of ${gib(s.total)}`);
  const i = r.isolation;
  L.push(`isolation: /dev/kvm ${i.kvm}, user namespaces ${i.userNamespaces}, cgroup v2 ${i.cgroupV2 ? 'yes' : 'no'}, root ${i.root ? 'yes' : 'no'}`);
  for (const [g, names] of Object.entries(r.tools)) L.push(`tools ${g}: ${names.length ? names.join(', ') : 'none'}`);
  const n = r.network;
  L.push(`network: listen on ephemeral port ${n.listenEphemeral.ok ? 'ok' : `failed (${n.listenEphemeral.error})`}; privileged ports ${n.privilegedPorts}`);
  L.push(`network: Wi-Fi ${n.wifiConnected === null ? 'unknown' : n.wifiConnected ? 'connected' : 'not connected'}; local address kinds: ${n.localAddressKinds.map((c) => `v${c.family} ${c.kind}`).join(', ') || 'none readable'}`);
  L.push(`network: public address kinds: ${n.publicAddressKinds.map((c) => `v${c.family} ${c.kind}`).join(', ') || 'not detected'}; global IPv6 ${n.ipv6Global ? 'yes' : 'no'}`);
  L.push(`network: NAT status ${n.cgnat.status.toUpperCase()}`);
  for (const e of n.cgnat.evidence) L.push(`  - ${showAddresses ? e : redact(e)}`);
  L.push(`network: inbound ${n.inbound}`);
  if (showAddresses) L.push(`addresses: local ${r.addresses.locals.join(', ') || 'none'}; public ${r.addresses.publicIps.join(', ') || 'none'}`);
  L.push('');
  L.push('Could contribute (observed, not accepted):');
  for (const x of r.assessment.can) L.push(`  + ${x}`);
  L.push('Cannot contribute as observed:');
  for (const x of r.assessment.cannot) L.push(`  - ${x}`);
  L.push('');
  L.push('Mail: run ops/mail/termux/aift-mail-termux-preflight.sh for the port 25 and PTR checks.');
  return L.join('\n');
}

// Replaces every IPv4 or IPv6 literal (with or without brackets, a zone id
// or an embedded IPv4 tail) by "[address]". Candidates are cut out as whole
// tokens and confirmed with net.isIP, so forms that a word-boundary regex
// misses ("::1", "fd00::", "::ffff:192.0.2.1", "fe80::1%wlan0") are covered
// and look-alikes such as times ("12:30") are left alone.
const ADDRESS_TOKEN = /\[?[0-9a-f:.]*[:.][0-9a-f:.]*(?:%[\w.-]+)?\]?/gi;
const bare = (t) => t.replace(/^\[/, '').replace(/\]$/, '').split('%')[0];
export function redact(text) {
  return String(text).replace(ADDRESS_TOKEN, (token) => {
    // Sentence punctuation can stick to the end of an address, so
    // redactWhole also tries the token with up to two trailing "." or ":"
    // moved outside the placeholder.
    const whole = redactWhole(token);
    if (whole !== null) return whole;
    // "[fe80::1]:22": a bracketed address followed by a port.
    const bracketed = /^\[([^\]]+)\](.*)$/.exec(token);
    if (bracketed && net.isIP(bracketed[1].split('%')[0])) return `[address]${bracketed[2]}`;
    // An address followed by a port ("::ffff:192.0.2.1:22", "10.0.0.1:22").
    const withPort = /^(.+):(\d{1,5})([.:]{0,2})$/.exec(token);
    if (withPort) {
      const head = redactWhole(withPort[1]);
      if (head !== null) return `${head}:${withPort[2]}${withPort[3]}`;
    }
    // An IPv4 address glued to a port or a label by a colon ("10.0.0.1:22",
    // "ip:192.168.0.1", "dst:10.0.0.1:443"): redact each colon-separated
    // part that is an IPv4 address on its own. IPv6 never reaches here
    // whole, because a valid IPv6 token is caught above.
    return token
      .split(':')
      .map((part) => redactWhole(part) ?? part)
      .join(':');
  });
}

// "[address]" plus any trailing sentence punctuation if the token (or the
// token with up to two trailing "." or ":" removed) is an address, else null.
function redactWhole(token) {
  let core = token;
  let rest = '';
  for (let i = 0; i < 3; i++) {
    if (core && net.isIP(bare(core))) return `[address]${rest}`;
    // A label's colon ("ip:fd00::1", "addr:::1") leaves one extra leading
    // colon on the token; keep it outside the placeholder.
    if (core.startsWith(':') && net.isIP(bare(core.slice(1))) === 6) return `:[address]${rest}`;
    if (!/[.:]$/.test(core)) break;
    rest = core.slice(-1) + rest;
    core = core.slice(0, -1);
  }
  return null;
}

// JSON-safe copy for sharing: without showAddresses, drops the raw address
// lists and redacts every evidence string, which can embed addresses.
export function forJson(r, { showAddresses = false } = {}) {
  const copy = JSON.parse(JSON.stringify(r));
  if (!showAddresses) {
    delete copy.addresses;
    copy.network.cgnat.evidence = (copy.network.cgnat.evidence || []).map(redact);
    // Home directory paths name the account; the label and sizes are enough.
    for (const s of copy.storage || []) delete s.path;
  }
  return copy;
}

async function main() {
  const args = new Set(process.argv.slice(2));
  const result = await probe({ offline: args.has('--offline') });
  const out = process.env.AIFT_CAPABILITY_OUT;
  if (out) {
    fs.writeFileSync(out, `${JSON.stringify(result, null, 2)}\n`, { mode: 0o600 });
    fs.chmodSync(out, 0o600);
  }
  if (args.has('--json')) {
    process.stdout.write(`${JSON.stringify(forJson(result, { showAddresses: args.has('--show-addresses') }), null, 2)}\n`);
  } else {
    process.stdout.write(`${render(result, { showAddresses: args.has('--show-addresses') })}\n`);
  }
}

if (import.meta.url === `file://${process.argv[1]}`) await main();

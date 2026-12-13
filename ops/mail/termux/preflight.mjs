// Preflight for a mail node (Termux phone or any host): can it deliver directly?
//
// READ-ONLY and mail-free: the SMTP check opens a TCP connection to port 25 of a
// public MX, reads the 220 greeting, writes only "QUIT", and closes. It never
// sends HELO/MAIL/RCPT/DATA. DNS lookups use DNS-over-HTTPS so they do not depend
// on Android's missing /etc/resolv.conf.
//
// Verdict (exactly one of):
//   CAN DELIVER DIRECTLY   outbound 25 works, public IP is a real global address,
//                          not behind carrier-grade NAT, and the PTR of every
//                          public IP forward-confirms to AIFT_MAIL_HOSTNAME.
//   DEV/TEST NODE ONLY     anything else.
import net from 'node:net';
import os from 'node:os';
import { execFile } from 'node:child_process';
import { writeFileSync, chmodSync } from 'node:fs';

export const VERDICT_OK = 'CAN DELIVER DIRECTLY';
export const VERDICT_DEV = 'DEV/TEST NODE ONLY';
// Configurable authorized SMTP connectivity target. Default is a neutral public
// MX; override with AIFT_SMTP_PROBE_HOST (comma-separated for fallback).
// No mandatory Google/Gmail dependency.
export const SMTP_PROBE_HOST = process.env.AIFT_SMTP_PROBE_HOST || 'smtp.gmail.com';
export const SMTP_PROBE_PORT = Number(process.env.AIFT_SMTP_PROBE_PORT) || 25;

// ---------------------------------------------------------------- IP helpers
function v4ToInt(ip) {
  const p = String(ip).split('.');
  if (p.length !== 4) return null;
  let n = 0;
  for (const part of p) {
    if (!/^\d{1,3}$/.test(part) || Number(part) > 255) return null;
    n = n * 256 + Number(part);
  }
  return n;
}
function inV4(ip, base, bits) {
  const a = v4ToInt(ip);
  const b = v4ToInt(base);
  if (a === null || b === null) return false;
  const size = 2 ** (32 - bits);
  return Math.floor(a / size) === Math.floor(b / size);
}

// Expands an IPv6 literal to 8 hextets (numbers) or null.
export function parseV6(ip) {
  let s = String(ip).toLowerCase().split('%')[0];
  if (!s.includes(':')) return null;
  const v4tail = /(\d+\.\d+\.\d+\.\d+)$/.exec(s);
  if (v4tail) {
    const n = v4ToInt(v4tail[1]);
    if (n === null) return null;
    s = s.replace(v4tail[1], `${((n >>> 16) & 0xffff).toString(16)}:${(n & 0xffff).toString(16)}`);
  }
  const halves = s.split('::');
  if (halves.length > 2) return null;
  const head = halves[0] ? halves[0].split(':') : [];
  const tail = halves.length === 2 && halves[1] ? halves[1].split(':') : [];
  const fill = 8 - head.length - tail.length;
  if ((halves.length === 1 && head.length !== 8) || fill < 0 || (halves.length === 2 && fill < 1)) return null;
  const all = [...head, ...Array(halves.length === 2 ? fill : 0).fill('0'), ...tail];
  if (all.length !== 8) return null;
  const out = all.map((h) => (/^[0-9a-f]{1,4}$/.test(h) ? parseInt(h, 16) : NaN));
  return out.some(Number.isNaN) ? null : out;
}

// -> { family: 4|6|0, kind: 'global'|'private'|'cgnat'|'loopback'|'linklocal'|'reserved'|'invalid' }
export function classifyIp(ip) {
  const s = String(ip || '').trim();
  if (v4ToInt(s) !== null) {
    if (inV4(s, '127.0.0.0', 8)) return { family: 4, kind: 'loopback' };
    if (inV4(s, '10.0.0.0', 8) || inV4(s, '172.16.0.0', 12) || inV4(s, '192.168.0.0', 16)) return { family: 4, kind: 'private' };
    if (inV4(s, '100.64.0.0', 10)) return { family: 4, kind: 'cgnat' };
    if (inV4(s, '169.254.0.0', 16)) return { family: 4, kind: 'linklocal' };
    if (inV4(s, '192.0.0.0', 24) || inV4(s, '0.0.0.0', 8) || inV4(s, '224.0.0.0', 3) || inV4(s, '192.0.2.0', 24) || inV4(s, '198.51.100.0', 24) || inV4(s, '203.0.113.0', 24) || inV4(s, '198.18.0.0', 15)) return { family: 4, kind: 'reserved' };
    return { family: 4, kind: 'global' };
  }
  const h = parseV6(s);
  if (h) {
    if (h.every((x, i) => x === (i === 7 ? 1 : 0))) return { family: 6, kind: 'loopback' };
    if ((h[0] & 0xffc0) === 0xfe80) return { family: 6, kind: 'linklocal' };
    if ((h[0] & 0xfe00) === 0xfc00) return { family: 6, kind: 'private' };
    if ((h[0] & 0xe000) === 0x2000 && !(h[0] === 0x2001 && h[1] === 0x0db8)) return { family: 6, kind: 'global' };
    return { family: 6, kind: 'reserved' };
  }
  return { family: 0, kind: 'invalid' };
}

// Name used for a PTR query: d.c.b.a.in-addr.arpa or nibble.ip6.arpa
export function reverseName(ip) {
  const s = String(ip).trim();
  if (v4ToInt(s) !== null) return `${s.split('.').reverse().join('.')}.in-addr.arpa`;
  const h = parseV6(s);
  if (!h) throw new Error('not an IP address');
  const nibbles = h.map((x) => x.toString(16).padStart(4, '0')).join('').split('').reverse().join('.');
  return `${nibbles}.ip6.arpa`;
}

// ------------------------------------------------------------ CGNAT assessment
// status: 'cgnat' | 'nat' | 'direct' | 'unknown', plus the evidence used.
export function assessCgnat({ publicIps = [], locals = [], wifiConnected = null }) {
  const evidence = [];
  const pub = new Set(publicIps);
  for (const ip of publicIps) {
    const k = classifyIp(ip).kind;
    if (k === 'cgnat' || k === 'private') evidence.push(`public address ${ip} is in a shared/private range`);
  }
  if (evidence.length) return { status: 'cgnat', evidence };
  const l4 = locals.filter((a) => classifyIp(a).family === 4);
  for (const a of l4) {
    if (classifyIp(a).kind === 'cgnat') evidence.push(`local address ${a} is in 100.64.0.0/10 (carrier-grade NAT range)`);
    if (inV4(a, '192.0.0.0', 29)) evidence.push(`local address ${a} is in 192.0.0.0/29 (464XLAT: IPv6-only mobile network)`);
  }
  if (evidence.length) return { status: 'cgnat', evidence };
  if (locals.some((a) => pub.has(a))) return { status: 'direct', evidence: ['a local interface holds the public address'] };
  const natted = l4.filter((a) => classifyIp(a).kind === 'private');
  if (natted.length) {
    if (wifiConnected === false) return { status: 'cgnat', evidence: [`local address ${natted[0]} differs from the public address and Wi-Fi is not connected: mobile data, so carrier NAT is almost certain`] };
    return { status: 'nat', evidence: [`local address ${natted[0]} is private and differs from the public address (${wifiConnected ? 'Wi-Fi router NAT' : 'cannot tell Wi-Fi from mobile data'})`] };
  }
  const g6 = locals.filter((a) => classifyIp(a).family === 6 && classifyIp(a).kind === 'global');
  if (g6.length && publicIps.some((ip) => classifyIp(ip).family === 6) && g6.some((a) => pub.has(a))) return { status: 'direct', evidence: ['global IPv6 address is held locally'] };
  return { status: 'unknown', evidence: ['could not read local interface addresses (Android often blocks this)'] };
}

// -------------------------------------------------------------------- verdict
export function decide({ smtp, publicIps, cgnat, ptr, expectedHost }) {
  const reasons = [];
  const warnings = [];
  if (smtp.state !== 'open') reasons.push(`outbound port 25 is not usable (${smtp.state})`);
  if (publicIps.length === 0) reasons.push('public IP address could not be determined');
  for (const ip of publicIps) {
    const k = classifyIp(ip).kind;
    if (k !== 'global') reasons.push(`public address ${ip} is not a global address (${k})`);
  }
  if (cgnat.status === 'cgnat') reasons.push('behind carrier-grade NAT (shared address, no stable identity, inbound impossible)');
  for (const p of ptr) {
    if (!p.names.length) reasons.push(`${p.ip} has no PTR record`);
    else if (!p.names.includes(expectedHost)) reasons.push(`PTR of ${p.ip} is ${p.names.join(', ')}, not ${expectedHost}`);
    else if (!p.forwardConfirmed) reasons.push(`PTR of ${p.ip} (${expectedHost}) does not resolve back to ${p.ip}`);
  }
  if (cgnat.status === 'nat') warnings.push('behind a NAT router: inbound mail (bounces, DMARC/TLS reports) cannot arrive without a port forward');
  warnings.push('Android cannot bind port 25 without root: this node cannot receive inbound mail itself');
  const verdict = reasons.length === 0 ? VERDICT_OK : VERDICT_DEV;
  return { verdict, reasons, warnings };
}

// ------------------------------------------------------------ real dependencies
export function connectSmtp(host, port, timeoutMs = 8000) {
  return new Promise((resolve) => {
    const started = Date.now();
    let done = false;
    let buf = '';
    const sock = net.createConnection({ host, port });
    const finish = (res) => {
      if (done) return;
      done = true;
      clearTimeout(timer);
      sock.destroy();
      resolve({ ...res, ms: Date.now() - started });
    };
    const timer = setTimeout(() => finish({ state: sock.connecting ? 'timeout' : 'no_banner' }), timeoutMs);
    sock.setEncoding('latin1');
    sock.on('data', (chunk) => {
      buf += chunk;
      if (!buf.includes('\n')) return;
      if (/^220[ -]/.test(buf)) {
        // The only command ever written. No HELO, MAIL, RCPT or DATA.
        try { sock.write('QUIT\r\n'); } catch { /* ignore */ }
        finish({ state: 'open', banner: buf.split('\r\n')[0].slice(0, 80) });
      } else {
        finish({ state: 'unexpected_banner', banner: buf.split('\r\n')[0].slice(0, 80) });
      }
    });
    sock.on('error', (err) => {
      const code = err && err.code;
      if (code === 'ECONNREFUSED') finish({ state: 'refused' });
      else if (code === 'ENETUNREACH' || code === 'EHOSTUNREACH') finish({ state: 'unreachable' });
      else if (code === 'ENOTFOUND' || code === 'EAI_AGAIN') finish({ state: 'dns_error' });
      else if (code === 'ETIMEDOUT') finish({ state: 'timeout' });
      else finish({ state: 'error', code: code || 'unknown' });
    });
    sock.on('close', () => finish({ state: 'closed_without_banner' }));
  });
}

async function httpText(url, headers = {}, timeoutMs = 6000) {
  const res = await fetch(url, { headers, signal: AbortSignal.timeout(timeoutMs) });
  if (!res.ok) throw new Error(`http ${res.status}`);
  return res.text();
}

export async function fetchPublicIps() {
  const out = [];
  for (const [family, urls] of [[4, ['https://api.ipify.org', 'https://ipv4.icanhazip.com']], [6, ['https://api6.ipify.org', 'https://ipv6.icanhazip.com']]]) {
    for (const url of urls) {
      try {
        const ip = (await httpText(url)).trim();
        if (classifyIp(ip).family === family) { out.push(ip); break; }
      } catch { /* try next, or this family is unavailable */ }
    }
  }
  return out;
}

async function doh(name, type) {
  const url = `https://cloudflare-dns.com/dns-query?name=${encodeURIComponent(name)}&type=${type}`;
  const json = JSON.parse(await httpText(url, { accept: 'application/dns-json' }, 8000));
  const answers = Array.isArray(json.Answer) ? json.Answer : [];
  return answers.filter((a) => a.type === (type === 'PTR' ? 12 : type === 'A' ? 1 : 28)).map((a) => String(a.data).replace(/\.$/, '').toLowerCase());
}

export const reverseDns = (ip) => doh(reverseName(ip), 'PTR').catch(() => []);
export async function forwardDns(name) {
  const [a, aaaa] = await Promise.all([doh(name, 'A').catch(() => []), doh(name, 'AAAA').catch(() => [])]);
  return [...a, ...aaaa];
}

export async function localAddresses() {
  try {
    const out = [];
    for (const list of Object.values(os.networkInterfaces())) {
      for (const a of list || []) if (!a.internal) out.push(a.address);
    }
    if (out.length) return out;
  } catch { /* Android 11+ can deny interface enumeration */ }
  return new Promise((resolve) => {
    execFile('ip', ['-o', 'addr', 'show'], { timeout: 4000 }, (err, stdout) => {
      if (err) return resolve([]);
      resolve([...String(stdout).matchAll(/inet6?\s+([0-9a-f:.]+)\//gi)].map((m) => m[1]).filter((a) => classifyIp(a).kind !== 'loopback'));
    });
  });
}

export function wifiConnected() {
  return new Promise((resolve) => {
    execFile('termux-wifi-connectioninfo', [], { timeout: 5000 }, (err, stdout) => {
      if (err) return resolve(null);
      try {
        const j = JSON.parse(stdout);
        resolve(j.supplicant_state === 'COMPLETED' && Boolean(j.ip && j.ip !== '0.0.0.0'));
      } catch { resolve(null); }
    });
  });
}

export const realDeps = { connectSmtp, fetchPublicIps, reverseDns, forwardDns, localAddresses, wifiConnected };

// ------------------------------------------------------------------ orchestration
export async function runPreflight({ deps = realDeps, env = process.env, now = () => new Date() } = {}) {
  const expectedHost = String(env.AIFT_MAIL_HOSTNAME || 'mail.aifreedomtrust.com').toLowerCase();
  const timeoutMs = Number(env.AIFT_PREFLIGHT_TIMEOUT_MS) || 8000;
  const probeHost = String(env.AIFT_SMTP_PROBE_HOST || SMTP_PROBE_HOST).split(',')[0].trim();
  const probePort = Number(env.AIFT_SMTP_PROBE_PORT) || SMTP_PROBE_PORT;
  const [smtp, publicIps, locals, wifi] = await Promise.all([
    deps.connectSmtp(probeHost, probePort, timeoutMs),
    deps.fetchPublicIps(),
    deps.localAddresses(),
    deps.wifiConnected(),
  ]);
  const cgnat = assessCgnat({ publicIps, locals, wifiConnected: wifi });
  const ptr = [];
  for (const ip of publicIps) {
    const names = ((await deps.reverseDns(ip)) || []).map((n) => n.toLowerCase());
    let forwardConfirmed = false;
    if (names.includes(expectedHost)) forwardConfirmed = ((await deps.forwardDns(expectedHost)) || []).includes(ip.toLowerCase());
    ptr.push({ ip, names, forwardConfirmed });
  }
  const { verdict, reasons, warnings } = decide({ smtp, publicIps, cgnat, ptr, expectedHost });
  return {
    checkedAt: now().toISOString(),
    expectedHost,
    smtp: { host: probeHost, port: probePort, ...smtp },
    publicIps,
    locals: locals.filter((a) => classifyIp(a).kind !== 'linklocal'),
    wifiConnected: wifi,
    cgnat,
    ptr,
    verdict,
    reasons,
    warnings,
  };
}

// ------------------------------------------------------------------ rendering
export function render(r) {
  const tag = (ok, warn) => (ok ? '[ OK ]' : warn ? '[WARN]' : '[FAIL]');
  const lines = [];
  lines.push('AIFT mail preflight (read-only; no mail is sent)');
  lines.push(`checked: ${r.checkedAt}`);
  lines.push('');
  lines.push(`${tag(r.smtp.state === 'open')} outbound port 25 -> ${r.smtp.host}:${r.smtp.port}: ${r.smtp.state}${r.smtp.banner ? ` (${r.smtp.banner})` : ''}`);
  lines.push(`${tag(r.publicIps.length > 0)} public IP: ${r.publicIps.length ? r.publicIps.join(', ') : 'not detected'}`);
  const cg = r.cgnat;
  lines.push(`${tag(cg.status === 'direct', cg.status !== 'cgnat')} CGNAT check: ${cg.status.toUpperCase()}${r.locals.length ? ` (local: ${r.locals.join(', ')})` : ''}`);
  for (const e of cg.evidence) lines.push(`         - ${e}`);
  for (const p of r.ptr) {
    const good = p.names.includes(r.expectedHost) && p.forwardConfirmed;
    lines.push(`${tag(good)} PTR of ${p.ip}: ${p.names.length ? p.names.join(', ') : 'none'}${good ? ' (forward-confirmed)' : ` (need ${r.expectedHost})`}`);
  }
  lines.push('');
  lines.push(`VERDICT: ${r.verdict}`);
  for (const x of r.reasons) lines.push(`  why: ${x}`);
  for (const x of r.warnings) lines.push(`  note: ${x}`);
  lines.push('');
  lines.push(r.verdict === VERDICT_OK
    ? 'Next: you still need DNS (A2), warm-up and the founder go-ahead. See docs/federation-mail-runbook.md.'
    : 'Use this node for loopback/dev tests only (aift-mail-termux-start.sh loopback). Move to a mail-capable host for real delivery: docs/federation-mail-runbook.md, "Moving to a mail-capable host".');
  return lines.join('\n');
}

async function main() {
  const json = process.argv.includes('--json');
  let result;
  try {
    result = await runPreflight();
  } catch (err) {
    process.stderr.write(`preflight failed: ${String(err && err.message).slice(0, 200)}\n`);
    process.exit(1);
  }
  const out = process.env.AIFT_PREFLIGHT_OUT;
  if (out) {
    try { writeFileSync(out, JSON.stringify(result, null, 2), { mode: 0o600 }); chmodSync(out, 0o600); } catch { /* best effort */ }
  }
  process.stdout.write(json ? `${JSON.stringify(result, null, 2)}\n` : `${render(result)}\n`);
  process.exit(result.verdict === VERDICT_OK ? 0 : 3);
}

if (import.meta.url === `file://${process.argv[1]}`) await main();

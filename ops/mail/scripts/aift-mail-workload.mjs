#!/usr/bin/env node
// Passwordless mail identity for Federation programs. Needs only Node 22.
//
// On the program's own node (the private key never leaves it):
//   keygen --key-file F --id booksmith --repository AIFreedomTrustFederation/booksmith-ai \
//          --from "Booksmith AI <booksmith@mail.aifreedomtrust.com>" \
//          --base-url https://booksmith.aifreedomtrust.com [--daily-cap 10] [--days 90]
//          prints the PUBLIC enrolment entry
//   send   --key-file F --id ID --url http://127.0.0.1:8787 --audience mail.aifreedomtrust.com --message-file M
// On the mail node (operator decision):
//   enroll --registry R --entry-file E [--sender-domain D]    add a program, or a new key for one
//   revoke --registry R --id ID [--kid KID] [--sender-domain D]
//   check  --registry R [--sender-domain D]
import { createPrivateKey, createPublicKey, generateKeyPairSync, randomBytes } from 'node:crypto';
import { closeSync, existsSync, fsyncSync, openSync, readFileSync, renameSync, statSync, unlinkSync, writeFileSync } from 'node:fs';
import { parseArgs } from 'node:util';
import { pathToFileURL } from 'node:url';
import { keyId, loadRegistry, MAX_KEY_DAYS, parseRegistry, REGISTRY_SCHEMA, SCOPE_SEND, signWorkloadRequest, WORKLOAD_SEND_PATH } from '../relay/src/workload.mjs';

const iso = (ms) => new Date(ms).toISOString();
const publicPart = (privateKey) => createPublicKey(privateKey).export({ format: 'jwk' }).x;

export function keygen({ keyFile, id, repository, from, baseUrl, dailyCap = 10, days = 90, now = Date.now() }) {
  if (!Number.isInteger(days) || days < 1 || days > MAX_KEY_DAYS) throw new Error(`days must be 1-${MAX_KEY_DAYS}`);
  const { privateKey } = generateKeyPairSync('ed25519');
  const publicKey = publicPart(privateKey);
  const entry = {
    id, repository, from, baseUrl, scopes: [SCOPE_SEND], dailyCap,
    keys: [{ kid: keyId(publicKey), publicKey, notBefore: iso(now), notAfter: iso(now + days * 86400000) }],
  };
  // Refuse bad metadata before any key reaches the disk.
  parseRegistry({ schema: REGISTRY_SCHEMA, workloads: [entry] }, { senderDomain: String(from).replace(/>\s*$/, '').split('@').pop() });
  // 'wx': an existing key is never overwritten.
  writeFileSync(keyFile, privateKey.export({ type: 'pkcs8', format: 'pem' }), { mode: 0o600, flag: 'wx' });
  return entry;
}

function saveRegistry(path, registry, senderDomain) {
  parseRegistry(registry, { senderDomain });
  const tmp = `${path}.${randomBytes(6).toString('hex')}.tmp`;
  const fd = openSync(tmp, 'wx', 0o644);
  try {
    writeFileSync(fd, `${JSON.stringify(registry, null, 2)}\n`);
    fsyncSync(fd);
  } catch (err) { closeSync(fd); unlinkSync(tmp); throw err; }
  closeSync(fd);
  renameSync(tmp, path);
}

function editRegistry(path, senderDomain, edit) {
  // Exclusive lock: two operators cannot overwrite each other's revocation.
  const lock = `${path}.lock`;
  const fd = openSync(lock, 'wx', 0o600);
  try {
    if (existsSync(path)) loadRegistry(path, { senderDomain });
    const registry = existsSync(path) ? JSON.parse(readFileSync(path, 'utf8')) : { schema: REGISTRY_SCHEMA, workloads: [] };
    edit(registry);
    saveRegistry(path, registry, senderDomain);
  } finally { closeSync(fd); unlinkSync(lock); }
}

export function enroll({ registry, entry, senderDomain }) {
  parseRegistry({ schema: REGISTRY_SCHEMA, workloads: [entry] }, { senderDomain });
  editRegistry(registry, senderDomain, (r) => {
    const current = r.workloads.find((w) => w.id === entry.id);
    if (!current) { r.workloads.push(entry); return; }
    if (current.revoked) throw new Error('identity is revoked; it cannot be re-enrolled by adding a key');
    // Rotation adds a key only. Changing sender, repository, links, scope or cap
    // through a key request is refused.
    for (const f of ['repository', 'from', 'baseUrl', 'dailyCap']) if (current[f] !== entry[f]) throw new Error(`${f} differs from the enrolled identity`);
    if (JSON.stringify(current.scopes) !== JSON.stringify(entry.scopes)) throw new Error('scopes differ from the enrolled identity');
    current.keys.push(...entry.keys);
  });
}

export function revoke({ registry, id, kid, senderDomain }) {
  editRegistry(registry, senderDomain, (r) => {
    const w = r.workloads.find((x) => x.id === id);
    if (!w) throw new Error('unknown identity');
    if (!kid) { w.revoked = true; return; }
    const key = w.keys.find((k) => k.kid === kid);
    if (!key) throw new Error('unknown key');
    key.revoked = true;
  });
}

export async function send({ keyFile, id, url, audience, message, now = Date.now(), fetchImpl = fetch }) {
  if ((statSync(keyFile).mode & 0o077) !== 0) throw new Error('key file must be 0600');
  const target = new URL(WORKLOAD_SEND_PATH, url);
  const loopback = ['127.0.0.1', '[::1]', 'localhost'].includes(target.hostname);
  if (target.protocol !== 'https:' && !(target.protocol === 'http:' && loopback)) throw new Error('relay url must be https, or http on loopback');
  const privateKey = createPrivateKey(readFileSync(keyFile));
  const body = JSON.stringify(message);
  const header = signWorkloadRequest({
    privateKey, id, kid: keyId(publicPart(privateKey)), audience, rawBody: Buffer.from(body),
    timestamp: Math.floor(now / 1000), nonce: randomBytes(16).toString('hex'),
  });
  const res = await fetchImpl(target, { method: 'POST', redirect: 'error', headers: { 'content-type': 'application/json', 'x-aift-workload': header }, body, signal: AbortSignal.timeout(15000) });
  return { status: res.status, body: await res.json() };
}

async function main(argv) {
  const [command, ...rest] = argv;
  const names = ['key-file', 'id', 'repository', 'from', 'base-url', 'daily-cap', 'days', 'registry', 'entry-file', 'kid', 'url', 'audience', 'message-file', 'sender-domain'];
  const { values: v } = parseArgs({ args: rest, options: Object.fromEntries(names.map((n) => [n, { type: 'string' }])) });
  const need = (...keys) => { for (const k of keys) if (!v[k]) throw new Error(`--${k} is required`); };
  const senderDomain = v['sender-domain'] || 'mail.aifreedomtrust.com';
  const json = (path) => JSON.parse(readFileSync(path, 'utf8'));
  if (command === 'keygen') {
    need('key-file', 'id', 'repository', 'from', 'base-url');
    const entry = keygen({ keyFile: v['key-file'], id: v.id, repository: v.repository, from: v.from, baseUrl: v['base-url'], dailyCap: Number(v['daily-cap'] ?? 10), days: Number(v.days ?? 90) });
    process.stdout.write(`${JSON.stringify(entry, null, 2)}\n`);
  } else if (command === 'enroll') {
    need('registry', 'entry-file');
    enroll({ registry: v.registry, entry: json(v['entry-file']), senderDomain });
    process.stdout.write('enrolled\n');
  } else if (command === 'revoke') {
    need('registry', 'id');
    revoke({ registry: v.registry, id: v.id, kid: v.kid, senderDomain });
    process.stdout.write('revoked\n');
  } else if (command === 'check') {
    need('registry');
    process.stdout.write(`valid: ${loadRegistry(v.registry, { senderDomain }).size} identities\n`);
  } else if (command === 'send') {
    need('key-file', 'id', 'url', 'audience', 'message-file');
    const result = await send({ keyFile: v['key-file'], id: v.id, url: v.url, audience: v.audience, message: json(v['message-file']) });
    process.stdout.write(`${result.status} ${JSON.stringify(result.body)}\n`);
    if (result.status !== 202) process.exitCode = 1;
  } else throw new Error('usage: aift-mail-workload.mjs keygen|enroll|revoke|check|send');
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  main(process.argv.slice(2)).catch((err) => { process.stderr.write(`aift-mail-workload: ${err.message}\n`); process.exitCode = 1; });
}

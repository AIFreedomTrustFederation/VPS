// Federation workload identity: passwordless, per-program authority to send mail.
//
// Each program holds an Ed25519 private key generated on its own node. The relay
// holds only PUBLIC keys, in a registry file the mail operator controls. There is
// no shared secret, mailbox password, external identity provider or network
// lookup: verification needs this file and node:crypto, nothing else.
//
// Header:  x-aift-workload: id=<id>,kid=<kid>,t=<unix s>,n=<32 hex>,sig=<base64url>
// The signature covers the method, path, audience (this relay node), identity,
// key, time, nonce and body digest, so a request cannot be moved to another
// route, relay or program, or have its body changed.
import { createHash, createPublicKey, sign as edSign, verify as edVerify } from 'node:crypto';
import { closeSync, fstatSync, openSync, readFileSync } from 'node:fs';
import { normalizeBaseUrl, parseFrom } from './policy.mjs';
import { DEFAULT_WINDOW_FUTURE_S, DEFAULT_WINDOW_PAST_S } from './signature.mjs';

export const REGISTRY_SCHEMA = 'aift.mail.workloads.v1';
export const WORKLOAD_SEND_PATH = '/v1/workload/send';
export const SCOPE_SEND = 'mail.send';
export const MAX_KEY_DAYS = 180;
export const MAX_KEYS = 4;
const MAX_REGISTRY_BYTES = 1024 * 1024;
const DAY_MS = 24 * 60 * 60 * 1000;

const ID = '[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?';
const ID_RE = new RegExp(`^${ID}$`);
const HEADER_RE = new RegExp(`^id=(${ID}),kid=([0-9a-f]{16}),t=(\\d{1,12}),n=([0-9a-f]{32}),sig=([A-Za-z0-9_-]{86})$`);
const REPO_RE = /^AIFreedomTrustFederation\/[A-Za-z0-9._-]{1,100}$/;
const PUBLIC_KEY_RE = /^[A-Za-z0-9_-]{43}$/;
const AUDIENCE_RE = /^[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?$/;
const TIME_RE = /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{3})?Z$/;

// `reason` is for the local log. Callers over HTTP get one generic answer, so
// the endpoint does not reveal which identities or keys exist.
export class WorkloadError extends Error {
  constructor(reason) { super(reason); this.name = 'WorkloadError'; this.reason = reason; }
}
export class RegistryError extends Error {
  constructor(reason) { super(reason); this.name = 'RegistryError'; this.reason = reason; }
}

const fail = (reason) => { throw new RegistryError(reason); };

function exactKeys(value, required, optional = []) {
  if (!value || typeof value !== 'object' || Array.isArray(value)) fail('registry_object_invalid');
  for (const key of required) if (!Object.hasOwn(value, key)) fail(`registry_missing_${key}`);
  for (const key of Object.keys(value)) if (!required.includes(key) && !optional.includes(key)) fail('registry_unexpected_field');
}

function time(value) {
  const ms = typeof value === 'string' && TIME_RE.test(value) ? Date.parse(value) : NaN;
  if (!Number.isFinite(ms)) fail('registry_time_invalid');
  return ms;
}

export function keyId(publicKey) {
  return createHash('sha256').update(Buffer.from(publicKey, 'base64url')).digest('hex').slice(0, 16);
}

function importPublicKey(value) {
  if (typeof value !== 'string' || !PUBLIC_KEY_RE.test(value)) fail('registry_key_invalid');
  if (Buffer.from(value, 'base64url').toString('base64url') !== value) fail('registry_key_invalid');
  try { return createPublicKey({ key: { kty: 'OKP', crv: 'Ed25519', x: value }, format: 'jwk' }); } catch { return fail('registry_key_invalid'); }
}

// Validates the WHOLE registry; one bad entry refuses the file rather than
// silently dropping or widening an identity. Returns Map id -> workload.
export function parseRegistry(json, { senderDomain }) {
  exactKeys(json, ['schema', 'workloads']);
  if (json.schema !== REGISTRY_SCHEMA) fail('registry_schema');
  if (!Array.isArray(json.workloads)) fail('registry_workloads_invalid');
  const out = new Map();
  const addresses = new Set();
  const publicKeys = new Set();
  for (const w of json.workloads) {
    exactKeys(w, ['id', 'repository', 'from', 'baseUrl', 'scopes', 'dailyCap', 'keys'], ['revoked']);
    if (typeof w.id !== 'string' || !ID_RE.test(w.id)) fail('registry_id_invalid');
    if (out.has(w.id)) fail('registry_id_duplicate');
    if (typeof w.repository !== 'string' || !REPO_RE.test(w.repository)) fail('registry_repository_invalid');
    if (w.revoked !== undefined && typeof w.revoked !== 'boolean') fail('registry_revoked_invalid');
    let sender;
    let base;
    try { sender = { raw: w.from, ...parseFrom(w.from, { allowLocalhost: senderDomain === 'localhost' }) }; } catch { fail('registry_from_invalid'); }
    if (sender.address.split('@')[1] !== senderDomain) fail('registry_from_domain');
    if (addresses.has(sender.address)) fail('registry_from_duplicate');
    addresses.add(sender.address);
    try { base = normalizeBaseUrl(w.baseUrl); } catch { fail('registry_base_url_invalid'); }
    if (!Array.isArray(w.scopes) || w.scopes.some((s) => s !== SCOPE_SEND) || new Set(w.scopes).size !== w.scopes.length) fail('registry_scope_invalid');
    if (!Number.isInteger(w.dailyCap) || w.dailyCap < 0 || w.dailyCap > 1000) fail('registry_daily_cap_invalid');
    if (!Array.isArray(w.keys) || w.keys.length > MAX_KEYS) fail('registry_keys_invalid');
    const keys = new Map();
    for (const k of w.keys) {
      exactKeys(k, ['kid', 'publicKey', 'notBefore', 'notAfter'], ['revoked']);
      const publicKey = importPublicKey(k.publicKey);
      if (k.kid !== keyId(k.publicKey)) fail('registry_kid_mismatch');
      if (publicKeys.has(k.publicKey)) fail('registry_key_duplicate');
      publicKeys.add(k.publicKey);
      if (k.revoked !== undefined && typeof k.revoked !== 'boolean') fail('registry_revoked_invalid');
      const notBefore = time(k.notBefore);
      const notAfter = time(k.notAfter);
      if (notAfter <= notBefore || notAfter - notBefore > MAX_KEY_DAYS * DAY_MS) fail('registry_key_lifetime');
      keys.set(k.kid, { publicKey, notBefore, notAfter, revoked: k.revoked === true });
    }
    out.set(w.id, { id: w.id, sender, base, scopes: w.scopes, dailyCap: w.dailyCap, revoked: w.revoked === true, keys });
  }
  return out;
}

// Read on every request, so a revocation takes effect at once with no restart.
export function loadRegistry(path, options) {
  let text;
  let fd;
  try {
    fd = openSync(path, 'r');
    const st = fstatSync(fd);
    if (!st.isFile() || st.size > MAX_REGISTRY_BYTES) fail('registry_file_invalid');
    if ((st.mode & 0o022) !== 0) fail('registry_file_writable');
    text = readFileSync(fd, 'utf8');
  } catch (err) {
    if (err instanceof RegistryError) throw err;
    fail('registry_unreadable');
  } finally {
    if (fd !== undefined) closeSync(fd);
  }
  let json;
  try { json = JSON.parse(text); } catch { fail('registry_not_json'); }
  return parseRegistry(json, options);
}

export function parseAudience(value) {
  if (typeof value !== 'string' || !AUDIENCE_RE.test(value)) throw new Error('workload audience must be a lowercase node name');
  return value;
}

function signingInput({ path, audience, id, kid, timestamp, nonce, rawBody }) {
  const digest = createHash('sha256').update(rawBody).digest('hex');
  return Buffer.from(['aift.mail.workload.v1', 'POST', path, audience, id, kid, timestamp, nonce, digest].join('\n'));
}

export function signWorkloadRequest({ privateKey, id, kid, audience, rawBody, timestamp, nonce, path = WORKLOAD_SEND_PATH }) {
  if (privateKey?.asymmetricKeyType !== 'ed25519') throw new Error('workload key must be Ed25519');
  const sig = edSign(null, signingInput({ path, audience: parseAudience(audience), id, kid, timestamp, nonce, rawBody }), privateKey).toString('base64url');
  return `id=${id},kid=${kid},t=${timestamp},n=${nonce},sig=${sig}`;
}

export function verifyWorkloadRequest({ header, rawBody, registry, audience, nowMs, scope = SCOPE_SEND, path = WORKLOAD_SEND_PATH }) {
  const match = typeof header === 'string' && header.length <= 400 ? HEADER_RE.exec(header) : null;
  if (!match) throw new WorkloadError('workload_header_invalid');
  const [, id, kid, t, nonce, sig] = match;
  const workload = registry.get(id);
  const key = workload?.keys.get(kid);
  if (!key) throw new WorkloadError('workload_unknown');
  const input = signingInput({ path, audience, id, kid, timestamp: t, nonce, rawBody });
  if (!edVerify(null, input, key.publicKey, Buffer.from(sig, 'base64url'))) throw new WorkloadError('workload_signature_invalid');
  if (workload.revoked || key.revoked) throw new WorkloadError('workload_revoked');
  if (nowMs < key.notBefore || nowMs >= key.notAfter) throw new WorkloadError('workload_key_expired');
  const nowS = Math.floor(nowMs / 1000);
  if (Number(t) < nowS - DEFAULT_WINDOW_PAST_S || Number(t) > nowS + DEFAULT_WINDOW_FUTURE_S) throw new WorkloadError('workload_time');
  if (!workload.scopes.includes(scope)) throw new WorkloadError('workload_scope');
  // Keyed on the signed identity + nonce, not on the signature bytes.
  return { workload, nonce: createHash('sha256').update(`workload:${id}:${nonce}`).digest('hex') };
}

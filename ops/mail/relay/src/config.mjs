// Configuration. Non-secret values come from the environment; every secret is
// read from a file under the mounted secrets directory (never from the
// environment, never from Compose files, never logged).
import { readFileSync, statSync } from 'node:fs';
import { createPrivateKey, createPublicKey } from 'node:crypto';
import { validNodeId } from './native-receipt.mjs';
import { join } from 'node:path';
import { normalizeBaseUrl, parseFrom } from './policy.mjs';

function readSecretFile(path, { required = true, label }) {
  if (!path) {
    if (required) throw new Error(`${label} file path is not configured`);
    return null;
  }
  const st = statSync(path);
  if ((st.mode & 0o077) !== 0) throw new Error(`${label} file must not be group/world accessible (chmod 0600)`);
  const value = readFileSync(path, 'utf8').trim();
  if (value.length < 32) throw new Error(`${label} must be at least 32 characters`);
  return value;
}

function readNativeRoutes(path, env, defaultFrom) {
  if (!path) return [];
  let parsed;
  try {
    parsed = JSON.parse(readFileSync(path, 'utf8'));
  } catch (err) {
    throw new Error(`MAIL_NATIVE_ROUTES_FILE is not valid JSON: ${String(err?.message || err).slice(0, 120)}`);
  }
  if (!Array.isArray(parsed)) throw new Error('MAIL_NATIVE_ROUTES_FILE must contain a JSON array');
  return parsed.map((route, index) => {
    const label = `native route ${index}`;
    if (!route || typeof route !== 'object') throw new Error(`${label} must be an object`);
    const { domain, url, secretFile, from, receiptNodeId, receiptPublicKeyFile } = route;
    const pinned = receiptNodeId !== undefined || receiptPublicKeyFile !== undefined;
    if (pinned && (!validNodeId(receiptNodeId) || typeof receiptPublicKeyFile !== 'string' || !receiptPublicKeyFile)) throw new Error(`${label} invalid receipt identity pin`);
    if (env.MAIL_NATIVE_REQUIRE_SIGNED_RECEIPTS === '1' && !pinned) throw new Error(`${label} signed receipt pin required`);
    const receiptPublicKey = pinned ? createPublicKey(readFileSync(receiptPublicKeyFile)) : null;
    if (pinned && receiptPublicKey.asymmetricKeyType !== 'ed25519') throw new Error(`${label} receipt key must be Ed25519`);
    if (typeof domain !== 'string' || !domain.trim()) throw new Error(`${label} needs a domain`);
    if (typeof url !== 'string' || !url) throw new Error(`${label} needs a url`);
    if (!secretFile) throw new Error(`${label} needs a secretFile`);
    let parsedUrl;
    try {
      parsedUrl = new URL(url);
    } catch {
      throw new Error(`${label} url is not a URL`);
    }
    const loopbackHttp = parsedUrl.protocol === 'http:' && env.MAIL_NATIVE_ALLOW_HTTP === '1' &&
      ['127.0.0.1', '[::1]', 'localhost'].includes(parsedUrl.hostname);
    if (parsedUrl.protocol !== 'https:' && !loopbackHttp) {
      throw new Error(`${label} url must be https (loopback http requires MAIL_NATIVE_ALLOW_HTTP=1)`);
    }
    if (parsedUrl.username || parsedUrl.password) throw new Error(`${label} url must not contain credentials`);
    let end = parsedUrl.pathname.length;
    while (end > 0 && parsedUrl.pathname[end - 1] === '/') end -= 1;
    return {
      domain: domain.trim().toLowerCase(),
      url: `${parsedUrl.origin}${parsedUrl.pathname.slice(0, end)}`,
      secret: readSecretFile(secretFile, { label: `${label} secret` }),
      from: typeof from === 'string' && from ? from : defaultFrom,
      receiptNodeId: pinned ? receiptNodeId : null,
      receiptPublicKey,
    };
  });
}

function readOutboxKeyFile(path, label = 'MAIL_OUTBOX_KEY_FILE') {
  if (!path) return null;
  const st = statSync(path);
  if ((st.mode & 0o077) !== 0) throw new Error(`${label} must not be group/world accessible (chmod 0600)`);
  const raw = readFileSync(path);
  let key = raw.length === 32 ? raw : null;
  if (!key) {
    const text = raw.toString('utf8').trim();
    if (/^[0-9a-f]{64}$/i.test(text)) key = Buffer.from(text, 'hex');
    else if (/^[A-Za-z0-9+/]{43}=?$/.test(text)) {
      const decoded = Buffer.from(text, 'base64');
      if (decoded.length === 32) key = decoded;
    }
  }
  if (!key || key.length !== 32) throw new Error(`${label} must contain a 32-byte key`);
  return key;
}

export function loadConfig(env = process.env) {
  if (!env.MAIL_FROM) throw new Error('MAIL_FROM is required');
  if (!env.MAIL_PUBLIC_BASE_URL) throw new Error('MAIL_PUBLIC_BASE_URL is required');
  const sender = { raw: env.MAIL_FROM, ...parseFrom(env.MAIL_FROM, { allowLocalhost: env.MAIL_ALLOW_LOCALHOST_SENDER === '1' }) };
  const hmacSecrets = [
    readSecretFile(env.MAIL_RELAY_HMAC_SECRET_FILE, { label: 'MAIL_RELAY_HMAC_SECRET' }),
    readSecretFile(env.MAIL_RELAY_HMAC_SECRET_NEXT_FILE, { required: false, label: 'MAIL_RELAY_HMAC_SECRET_NEXT' }),
  ].filter(Boolean);
  const warmupStart = env.MAIL_WARMUP_START || null;
  if (warmupStart && !/^\d{4}-\d{2}-\d{2}$/.test(warmupStart)) throw new Error('MAIL_WARMUP_START must be YYYY-MM-DD');
  const steadyDailyCap = Number(env.MAIL_DAILY_CAP_MAX || 1000);
  if (!Number.isInteger(steadyDailyCap) || steadyDailyCap < 0) throw new Error('MAIL_DAILY_CAP_MAX must be a non-negative integer');
  const stateDir = env.MAIL_RELAY_STATE_DIR || '/var/lib/aift-mail-relay';
  const retentionDays = Number(env.MAIL_MAILBOX_RETENTION_DAYS ?? 30);
  if (!Number.isFinite(retentionDays) || retentionDays < 0) throw new Error('MAIL_MAILBOX_RETENTION_DAYS must be a non-negative number');
  const outboxDir = env.MAIL_OUTBOX_DIR || null;
  const outboxKeyFile = env.MAIL_OUTBOX_KEY_FILE || null;
  if (outboxDir && !outboxKeyFile) throw new Error('MAIL_OUTBOX_KEY_FILE is required when MAIL_OUTBOX_DIR is set');
  if (outboxKeyFile && !outboxDir) throw new Error('MAIL_OUTBOX_DIR is required when MAIL_OUTBOX_KEY_FILE is set');
  const outboxMaxRecords = Number(env.MAIL_OUTBOX_MAX_RECORDS || 1000);
  if (!Number.isSafeInteger(outboxMaxRecords) || outboxMaxRecords < 1) throw new Error('MAIL_OUTBOX_MAX_RECORDS must be a positive integer');
  const outboxRetentionDays = Number(env.MAIL_OUTBOX_RETENTION_DAYS ?? 7);
  if (!Number.isFinite(outboxRetentionDays) || outboxRetentionDays < 0) throw new Error('MAIL_OUTBOX_RETENTION_DAYS must be a non-negative number');
  const outboxIntervalMs = Number(env.MAIL_OUTBOX_INTERVAL_MS || 2000);
  if (!Number.isSafeInteger(outboxIntervalMs) || outboxIntervalMs < 250) throw new Error('MAIL_OUTBOX_INTERVAL_MS must be an integer >= 250');
  const outboxKey = readOutboxKeyFile(outboxDir ? outboxKeyFile : null);
  const receiptNodeId = env.MAIL_NATIVE_NODE_ID || null;
  const receiptKeyFile = env.MAIL_NATIVE_RECEIPT_KEY_FILE || null;
  if (Boolean(receiptNodeId) !== Boolean(receiptKeyFile) || (receiptNodeId && !validNodeId(receiptNodeId))) throw new Error('invalid native receipt identity configuration');
  if (env.MAIL_NATIVE_REQUIRE_SIGNED_RECEIPTS === '1' && !receiptKeyFile) throw new Error('native receipt signing key required');
  let receiptPrivateKey = null;
  if (receiptKeyFile) {
    const st = statSync(receiptKeyFile);
    if (!st.isFile() || (st.mode & 0o077)) throw new Error('native receipt key must be a private file');
    receiptPrivateKey = createPrivateKey(readFileSync(receiptKeyFile));
    if (receiptPrivateKey.asymmetricKeyType !== 'ed25519') throw new Error('native receipt key must be Ed25519');
  }
  const nativeRoutes = readNativeRoutes(env.MAIL_NATIVE_ROUTES_FILE, env, sender.raw);
  const requireLeases = env.MAIL_NATIVE_REQUIRE_LEASES === '1';
  const leasePeers = new Map();
  if (requireLeases) {
    if (!receiptPrivateKey || env.MAIL_NATIVE_REQUIRE_SIGNED_RECEIPTS !== '1' || !env.MAIL_MAILBOX_KEY_FILE ||
        !env.MAIL_NATIVE_LEASE_PEERS_FILE || (nativeRoutes.length && !outboxDir)) throw new Error('strict leases require node signing, signed receipts, encrypted mailbox, peer pins and durable outbound queue');
    const peers = JSON.parse(readFileSync(env.MAIL_NATIVE_LEASE_PEERS_FILE, 'utf8'));
    if (!Array.isArray(peers) || peers.length < 1 || peers.length > 1000) throw new Error('invalid lease peers');
    for (const peer of peers) {
      if (!peer || !validNodeId(peer.nodeId) || leasePeers.has(peer.nodeId) || typeof peer.publicKeyFile !== 'string') throw new Error('invalid lease peer pin');
      const key = createPublicKey(readFileSync(peer.publicKeyFile));
      if (key.asymmetricKeyType !== 'ed25519') throw new Error('lease peer key must be Ed25519');
      leasePeers.set(peer.nodeId, key);
    }
  }
  return {
    listenHost: env.MAIL_RELAY_LISTEN_HOST || '127.0.0.1',
    port: Number(env.MAIL_RELAY_PORT || 8787),
    stateDir,
    killSwitchFile: env.MAIL_RELAY_KILL_FILE || '/var/lib/aift-mail-relay/KILL',
    disabled: env.MAIL_RELAY_DISABLED === '1',
    sender,
    base: normalizeBaseUrl(env.MAIL_PUBLIC_BASE_URL),
    hmacSecrets,
    bearerToken: readSecretFile(env.MAIL_RELAY_BEARER_TOKEN_FILE, { required: false, label: 'MAIL_RELAY_BEARER_TOKEN' }),
    hashKey: readSecretFile(env.MAIL_RELAY_HASH_KEY_FILE, { label: 'MAIL_RELAY_HASH_KEY' }),
    webhookToken: readSecretFile(env.MOX_WEBHOOK_TOKEN_FILE, { label: 'MOX_WEBHOOK_TOKEN' }),
    mox: {
      baseUrl: env.MOX_WEBAPI_URL || 'http://127.0.0.1:1080/webapi/v0/',
      login: env.MOX_WEBAPI_LOGIN || sender.address,
      password: readSecretFile(env.MOX_WEBAPI_PASSWORD_FILE, { label: 'MOX_WEBAPI_PASSWORD' }),
    },
    nativeRoutes,
    requireLeases, leasePeers,
    receiptNodeId, receiptPrivateKey,
    mailboxToken: readSecretFile(env.MAIL_MAILBOX_TOKEN_FILE, { required: false, label: 'MAIL_MAILBOX_TOKEN' }),
    mailboxDir: env.MAIL_MAILBOX_DIR || '/var/lib/aift-mailbox',
    mailboxKey: readOutboxKeyFile(env.MAIL_MAILBOX_KEY_FILE, 'MAIL_MAILBOX_KEY_FILE'),
    mailboxRetentionMs: retentionDays * 24 * 60 * 60 * 1000,
    warmupStart,
    steadyDailyCap,
    outboxDir,
    outboxKey,
    outboxMaxRecords,
    outboxRetentionMs: outboxRetentionDays * 24 * 60 * 60 * 1000,
    outboxIntervalMs,
  };
}

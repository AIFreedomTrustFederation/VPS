// Configuration. Non-secret values come from the environment; every secret is
// read from a file under the mounted secrets directory (never from the
// environment, never from Compose files, never logged).
import { readFileSync, statSync } from 'node:fs';
import { normalizeBaseUrl, parseFrom, parseEnabledIdentities, buildSenderIdentities } from './policy.mjs';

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

export function loadConfig(env = process.env) {
  if (!env.MAIL_FROM) throw new Error('MAIL_FROM is required');
  if (!env.MAIL_PUBLIC_BASE_URL) throw new Error('MAIL_PUBLIC_BASE_URL is required');
  const sender = { raw: env.MAIL_FROM, ...parseFrom(env.MAIL_FROM, { allowLocalhost: env.MAIL_ALLOW_LOCALHOST_SENDER === '1' }) };
  const identities = buildSenderIdentities(sender, parseEnabledIdentities(env.MAIL_SENDER_IDENTITIES));
  const hmacSecrets = [
    readSecretFile(env.MAIL_RELAY_HMAC_SECRET_FILE, { label: 'MAIL_RELAY_HMAC_SECRET' }),
    readSecretFile(env.MAIL_RELAY_HMAC_SECRET_NEXT_FILE, { required: false, label: 'MAIL_RELAY_HMAC_SECRET_NEXT' }),
  ].filter(Boolean);
  // Existing gateway keys authorize the default identity only. Every additional
  // identity requires its own independently provisioned secret. Never fall back.
  const senderHmacSecrets = new Map();
  const usedSecrets = new Set(hmacSecrets);
  for (const identity of identities.values()) {
    if (identity.key === 'default') continue;
    const name = 'MAIL_SENDER_HMAC_' + identity.key.toUpperCase().replaceAll('-', '_');
    const key = readSecretFile(env[`${name}_FILE`], { label: name });
    if (usedSecrets.has(key)) throw new Error('MAIL_SENDER_HMAC: keys must be distinct');
    usedSecrets.add(key);
    senderHmacSecrets.set(identity.key, [key]);
  }
  const warmupStart = env.MAIL_WARMUP_START || null;
  if (warmupStart && !/^\d{4}-\d{2}-\d{2}$/.test(warmupStart)) throw new Error('MAIL_WARMUP_START must be YYYY-MM-DD');
  const steadyDailyCap = Number(env.MAIL_DAILY_CAP_MAX || 1000);
  if (!Number.isInteger(steadyDailyCap) || steadyDailyCap < 0) throw new Error('MAIL_DAILY_CAP_MAX must be a non-negative integer');
  return {
    listenHost: env.MAIL_RELAY_LISTEN_HOST || '127.0.0.1',
    port: Number(env.MAIL_RELAY_PORT || 8787),
    stateDir: env.MAIL_RELAY_STATE_DIR || '/var/lib/aift-mail-relay',
    killSwitchFile: env.MAIL_RELAY_KILL_FILE || '/var/lib/aift-mail-relay/KILL',
    disabled: env.MAIL_RELAY_DISABLED === '1',
    sender,
    identities,
    base: normalizeBaseUrl(env.MAIL_PUBLIC_BASE_URL),
    hmacSecrets,
    senderHmacSecrets,
    bearerToken: readSecretFile(env.MAIL_RELAY_BEARER_TOKEN_FILE, { required: false, label: 'MAIL_RELAY_BEARER_TOKEN' }),
    hashKey: readSecretFile(env.MAIL_RELAY_HASH_KEY_FILE, { label: 'MAIL_RELAY_HASH_KEY' }),
    webhookToken: readSecretFile(env.MOX_WEBHOOK_TOKEN_FILE, { label: 'MOX_WEBHOOK_TOKEN' }),
    mox: {
      baseUrl: env.MOX_WEBAPI_URL || 'http://127.0.0.1:1080/webapi/v0/',
      login: env.MOX_WEBAPI_LOGIN || sender.address,
      password: readSecretFile(env.MOX_WEBAPI_PASSWORD_FILE, { label: 'MOX_WEBAPI_PASSWORD' }),
    },
    warmupStart,
    steadyDailyCap,
  };
}

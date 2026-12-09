// Configuration from the Worker environment. Non-secret values are `vars` in
// wrangler.jsonc; secrets (HMAC key(s), recipient hash key) are Worker secrets, never in the repo.
import { normalizeBaseUrl, parseFrom, parseEnabledIdentities, buildSenderIdentities } from './policy.mjs';

function secret(env, name, { required = true } = {}) {
  const value = typeof env[name] === 'string' ? env[name].trim() : '';
  if (!value) {
    if (required) throw new Error(`${name} is not configured`);
    return null;
  }
  if (value.length < 32) throw new Error(`${name} must be at least 32 characters`);
  return value;
}

export function loadConfig(env) {
  if (!env.MAIL_FROM) throw new Error('MAIL_FROM is required');
  if (!env.MAIL_PUBLIC_BASE_URL) throw new Error('MAIL_PUBLIC_BASE_URL is required');
  const sender = { raw: env.MAIL_FROM, ...parseFrom(env.MAIL_FROM) };
  const identities = buildSenderIdentities(sender, parseEnabledIdentities(env.MAIL_SENDER_IDENTITIES));
  const hmacSecrets = [secret(env, 'MAIL_RELAY_HMAC_SECRET'), secret(env, 'MAIL_RELAY_HMAC_SECRET_NEXT', { required: false })].filter(Boolean);
  // Existing gateway keys authorize the default identity only. Every additional
  // identity requires its own independently provisioned secret. Never fall back.
  const senderHmacSecrets = new Map();
  const usedSecrets = new Set(hmacSecrets);
  for (const identity of identities.values()) {
    if (identity.key === 'default') continue;
    const name = 'MAIL_SENDER_HMAC_' + identity.key.toUpperCase().replaceAll('-', '_');
    const key = secret(env, name);
    if (usedSecrets.has(key)) throw new Error('MAIL_SENDER_HMAC: keys must be distinct');
    usedSecrets.add(key);
    senderHmacSecrets.set(identity.key, [key]);
  }
  const warmupStart = env.MAIL_WARMUP_START || null;
  if (warmupStart && !/^\d{4}-\d{2}-\d{2}$/.test(warmupStart)) throw new Error('MAIL_WARMUP_START must be YYYY-MM-DD');
  const steadyDailyCap = Number(env.MAIL_DAILY_CAP_MAX || 1000);
  if (!Number.isInteger(steadyDailyCap) || steadyDailyCap < 0) throw new Error('MAIL_DAILY_CAP_MAX must be a non-negative integer');
  return {
    sender,
    identities,
    base: normalizeBaseUrl(env.MAIL_PUBLIC_BASE_URL),
    hmacSecrets,
    senderHmacSecrets,
    hashKey: secret(env, 'MAIL_RELAY_HASH_KEY'),
    disabled: env.MAIL_RELAY_DISABLED === '1',
    warmupStart,
    steadyDailyCap,
  };
}

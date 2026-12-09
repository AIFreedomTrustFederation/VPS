import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdtempSync, writeFileSync, chmodSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { loadConfig } from '../src/config.mjs';
import { MoxClient } from '../src/mox-client.mjs';

function secretsDir() {
  const dir = mkdtempSync(join(tmpdir(), 'relay-cfg-'));
  const put = (name, value = 'x'.repeat(40), mode = 0o600) => { const p = join(dir, name); writeFileSync(p, `${value}\n`); chmodSync(p, mode); return p; };
  return { dir, put };
}

test('loads secrets from 0600 files and non-secrets from env', () => {
  const { dir, put } = secretsDir();
  try {
    const cfg = loadConfig({
      MAIL_FROM: 'AI Freedom Trust Federation <no-reply@mail.aifreedomtrust.com>',
      MAIL_PUBLIC_BASE_URL: 'https://booksmith.aifreedomtrust.com',
      MAIL_RELAY_HMAC_SECRET_FILE: put('hmac'),
      MAIL_RELAY_HASH_KEY_FILE: put('hash'),
      MOX_WEBHOOK_TOKEN_FILE: put('hook'),
      MOX_WEBAPI_PASSWORD_FILE: put('pw'),
      MAIL_WARMUP_START: '2026-12-15',
    });
    assert.equal(cfg.hmacSecrets.length, 1);
    assert.equal(cfg.sender.address, 'no-reply@mail.aifreedomtrust.com');
    assert.equal(cfg.mox.login, 'no-reply@mail.aifreedomtrust.com');
    assert.equal(cfg.listenHost, '127.0.0.1');
    assert.equal(cfg.bearerToken, null);
  } finally { rmSync(dir, { recursive: true, force: true }); }
});

test('refuses group/world-readable or short secrets, and bad settings', () => {
  const { dir, put } = secretsDir();
  try {
    const base = {
      MAIL_FROM: 'AI Freedom Trust Federation <no-reply@mail.aifreedomtrust.com>',
      MAIL_PUBLIC_BASE_URL: 'https://booksmith.aifreedomtrust.com',
      MAIL_RELAY_HASH_KEY_FILE: put('hash'),
      MOX_WEBHOOK_TOKEN_FILE: put('hook'),
      MOX_WEBAPI_PASSWORD_FILE: put('pw'),
    };
    assert.throws(() => loadConfig({ ...base, MAIL_RELAY_HMAC_SECRET_FILE: put('h1', 'x'.repeat(40), 0o644) }), /chmod 0600/);
    assert.throws(() => loadConfig({ ...base, MAIL_RELAY_HMAC_SECRET_FILE: put('h2', 'short') }), /at least 32/);
    assert.throws(() => loadConfig({ ...base }), /file path is not configured/);
    assert.throws(() => loadConfig({ ...base, MAIL_RELAY_HMAC_SECRET_FILE: put('h3'), MAIL_PUBLIC_BASE_URL: 'http://x.example' }), /https/);
    assert.throws(() => loadConfig({ ...base, MAIL_RELAY_HMAC_SECRET_FILE: put('h4'), MAIL_WARMUP_START: 'soon' }), /YYYY-MM-DD/);
  } finally { rmSync(dir, { recursive: true, force: true }); }
});

test('Mox webapi URL must be loopback', () => {
  assert.throws(() => new MoxClient({ baseUrl: 'https://mail.example.org/webapi/v0/', login: 'a', password: 'b' }), /loopback/);
  assert.doesNotThrow(() => new MoxClient({ baseUrl: 'http://127.0.0.1:1080/webapi/v0/', login: 'a', password: 'b' }));
});

test('a localhost sender is accepted only with MAIL_ALLOW_LOCALHOST_SENDER=1 (Termux loopback mode)', () => {
  const { dir, put } = secretsDir();
  try {
    const env = {
      MAIL_FROM: 'AI Freedom Trust Federation <no-reply@localhost>',
      MAIL_PUBLIC_BASE_URL: 'https://booksmith.aifreedomtrust.com',
      MAIL_RELAY_HMAC_SECRET_FILE: put('hmac'),
      MAIL_RELAY_HASH_KEY_FILE: put('hash'),
      MOX_WEBHOOK_TOKEN_FILE: put('hook'),
      MOX_WEBAPI_PASSWORD_FILE: put('pw'),
    };
    assert.throws(() => loadConfig(env), /sender_invalid|recipient_invalid/);
    assert.throws(() => loadConfig({ ...env, MAIL_ALLOW_LOCALHOST_SENDER: '0' }), /sender_invalid|recipient_invalid/);
    assert.equal(loadConfig({ ...env, MAIL_ALLOW_LOCALHOST_SENDER: '1' }).sender.address, 'no-reply@localhost');
  } finally { rmSync(dir, { recursive: true, force: true }); }
});

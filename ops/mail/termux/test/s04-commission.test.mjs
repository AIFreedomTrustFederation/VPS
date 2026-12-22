// S0.4 contract checks. These read the actual implementation and fail if the
// required protections are missing.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, join } from 'node:path';

const here = dirname(fileURLToPath(import.meta.url));
const script = readFileSync(join(here, '../../scripts/aift-mail-commission-fiam.sh'), 'utf8');

test('TLS verification is never disabled', () => {
  assert.doesNotMatch(script, /CERT_NONE/);
  assert.doesNotMatch(script, /check_hostname\s*=\s*False/);
  assert.match(script, /load_verify_locations/);
});

test('existing verified flag is protected', () => {
  assert.match(script, /FIAM_INBOX_COMMISSIONED=verified/);
  assert.match(script, /refusing to replace secrets/);
});

test('explicit repository is targeted', () => {
  assert.match(script, /AIFreedomTrustFederation\/www\.aifreedomtrust\.com/);
});

test('Google remains removed as default probe', () => {
  const preflight = readFileSync(join(here, '../preflight.mjs'), 'utf8');
  assert.doesNotMatch(preflight, /gmail/);
});

// S0.3 / S0.10 regression checks for commissioning integrity.
// These verify the source contract of aift-mail-commission-fiam.sh rather than
// re-implementing its logic. They fail if the false-success paths return.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, join } from 'node:path';

const here = dirname(fileURLToPath(import.meta.url));
const script = readFileSync(join(here, '../../scripts/aift-mail-commission-fiam.sh'), 'utf8');

test('TLS socket response alone does not set LOCALLY_ACCEPTED', () => {
  assert.doesNotMatch(script, /openssl s_client.*LOCALLY_ACCEPTED/);
  assert.match(script, /verify_local_imap/);
  assert.match(script, /UIDPLUS/);
  assert.match(script, /UIDVALIDITY/);
});

test('secret upload does not set PRODUCTION_COMMISSIONED or the verified variable', () => {
  // The script may mention or read the flag; it must not assign it to verified.
  // Protective error messages that mention the string are allowed.
  assert.doesNotMatch(script, /gh variable set FIAM_INBOX_COMMISSIONED/);
  assert.doesNotMatch(script, /FIAM_INBOX_COMMISSIONED=verified/);
  assert.doesNotMatch(script, /STATE="PRODUCTION_COMMISSIONED"/);
  assert.match(script, /Verified flag left unset/);
});

test('loopback host is refused for production upload unless explicitly overridden', () => {
  assert.match(script, /AIFT_ALLOW_LOOPBACK_UPLOAD/);
  assert.match(script, /refusing to upload loopback/);
});

test('states are only advanced by the documented checks', () => {
  assert.match(script, /STATE="PREPARED"/);
  assert.match(script, /STATE="LOCALLY_ACCEPTED"/);
  assert.match(script, /STATE="ISOLATED_PROTOCOL_ACCEPTED"/);
  // HOSTED and PRODUCTION are not claimed by this script
  assert.doesNotMatch(script, /STATE="HOSTED_ACCEPTED"/);
  assert.doesNotMatch(script, /STATE="PRODUCTION_COMMISSIONED"/);
});

test('Google is not the default SMTP probe', () => {
  const preflight = readFileSync(join(here, '../preflight.mjs'), 'utf8');
  assert.doesNotMatch(preflight, /gmail-smtp-in/);
  assert.doesNotMatch(preflight, /smtp\.gmail\.com/);
  assert.match(preflight, /not_configured/);
});

test('receipt validation rejects future dates and nonpositive UIDVALIDITY', () => {
  assert.match(script, /if ft > now/);
  assert.match(script, /uv <= 0/);
  assert.match(script, /REQUIRED_CHECKS/);
});

test('port upload is fatal and partial secret upload is refused', () => {
  assert.match(script, /PORT secret failed/);
  assert.match(script, /commissioning flag cannot be reliably determined/);
});

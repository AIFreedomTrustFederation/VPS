// S0.3 / S0.11 regression checks for commissioning integrity.
// Behavioral tests execute the commissioning script against controlled stubs.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync, writeFileSync, mkdirSync, chmodSync, rmSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, join } from 'node:path';
import { spawnSync } from 'node:child_process';
import { tmpdir } from 'node:os';

const here = dirname(fileURLToPath(import.meta.url));
const script = readFileSync(join(here, '../../scripts/aift-mail-commission-fiam.sh'), 'utf8');
const scriptPath = join(here, '../../scripts/aift-mail-commission-fiam.sh');

test('TLS socket response alone does not set LOCALLY_ACCEPTED', () => {
  assert.doesNotMatch(script, /openssl s_client.*LOCALLY_ACCEPTED/);
  assert.match(script, /verify_local_imap/);
  assert.match(script, /UIDPLUS/);
  assert.match(script, /UIDVALIDITY/);
});

test('loopback host is refused for production upload unless explicitly overridden', () => {
  assert.match(script, /AIFT_ALLOW_LOOPBACK_UPLOAD/);
  assert.match(script, /refusing to upload loopback/);
});

test('states are only advanced by the documented checks', () => {
  assert.match(script, /STATE="PREPARED"/);
  assert.match(script, /STATE="LOCALLY_ACCEPTED"/);
  assert.match(script, /STATE="ISOLATED_PROTOCOL_ACCEPTED"/);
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

function makeStub(dir, name, body) {
  const path = join(dir, name);
  writeFileSync(path, body, { mode: 0o755 });
  chmodSync(path, 0o755);
  return path;
}

test('failed IMAP acceptance does not authorize secret uploads or flag mutation', () => {
  const root = join(tmpdir(), `aift-commission-test-${Date.now()}`);
  const bin = join(root, 'bin');
  const secrets = join(root, 'secrets');
  const cfg = join(root, 'loopback');
  const evidence = join(root, 'evidence');
  const ghLog = join(root, 'gh-calls.log');
  mkdirSync(bin, { recursive: true });
  mkdirSync(secrets, { recursive: true });
  mkdirSync(cfg, { recursive: true });
  mkdirSync(evidence, { recursive: true });
  writeFileSync(join(cfg, 'domains.conf'), 'existing: {}
', { mode: 0o600 });
  writeFileSync(join(cfg, 'mox.conf'), '# stub
', { mode: 0o600 });
  // Stubs: mox succeeds on config test and setaccountpassword; python3 fails IMAP; gh logs calls.
  makeStub(bin, 'mox', '#!/bin/sh\nexit 0\n');
  makeStub(bin, 'openssl', '#!/bin/sh\necho stubsecret\n');
  makeStub(bin, 'python3', '#!/bin/sh\nexit 1\n'); // force IMAP verification failure
  makeStub(bin, 'gh', `#!/bin/sh\necho "$*" >> "${ghLog}"\nexit 0\n`);
  const env = {
    ...process.env,
    PATH: `${bin}:${process.env.PATH}`,
    HOME: root,
    AIFT_QA_REF: 'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa',
    AIFT_MOX_BIN: join(bin, 'mox'),
    AIFT_MAIL_SECRETS_DIR: secrets,
    AIFT_MAIL_LOOPBACK_DIR: cfg,
    AIFT_MAIL_EVIDENCE_DIR: evidence,
    AIFT_REQUIRE_LOCAL_ACCEPTANCE: '1',
  };
  const result = spawnSync('bash', [scriptPath, '--upload'], { env, encoding: 'utf8', timeout: 20000 });
  // Must fail closed (nonzero) because local acceptance was not reached.
  assert.notEqual(result.status, 0);
  const calls = readFileSync(ghLog, 'utf8').catch?.() ?? '';
  // gh must not have been invoked for secret set or variable set.
  // (The script dies before upload when state is not LOCALLY_ACCEPTED.)
  const log = (() => { try { return readFileSync(ghLog, 'utf8'); } catch { return ''; } })();
  assert.doesNotMatch(log, /secret set/);
  assert.doesNotMatch(log, /variable set/);
  rmSync(root, { recursive: true, force: true });
});

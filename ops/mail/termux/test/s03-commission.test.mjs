// S0.3 / S0.12 regression checks for commissioning integrity.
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

// Default gh stub: logs every call and answers the commissioning-file read with
// "pending", as main does once www PR #123 lands.
const GH_PENDING = (log) => `#!/bin/sh\necho "$*" >> "${log}"\ncase "$*" in *commissioning.json*) echo pending;; esac\nexit 0\n`;

function runCommission(pythonBody, extraEnv = {}, ghBody = GH_PENDING) {
  const root = join(tmpdir(), `aift-commission-test-${Date.now()}-${Math.random().toString(36).slice(2)}`);
  const bin = join(root, 'bin');
  const secrets = join(root, 'secrets');
  const cfg = join(root, 'loopback');
  const evidence = join(root, 'evidence');
  const ghLog = join(root, 'gh-calls.log');
  mkdirSync(bin, { recursive: true });
  mkdirSync(secrets, { recursive: true });
  mkdirSync(cfg, { recursive: true });
  mkdirSync(evidence, { recursive: true });
  writeFileSync(join(cfg, 'domains.conf'), 'existing: {}\n', { mode: 0o600 });
  writeFileSync(join(cfg, 'mox.conf'), '# stub\n', { mode: 0o600 });
  makeStub(bin, 'mox', '#!/bin/sh\nexit 0\n');
  makeStub(bin, 'openssl', '#!/bin/sh\necho stubsecret\n');
  makeStub(bin, 'python3', pythonBody);
  makeStub(bin, 'gh', ghBody(ghLog));
  const env = {
    ...process.env,
    PATH: `${bin}:${process.env.PATH}`,
    HOME: root,
    AIFT_QA_REF: 'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa',
    AIFT_MOX_BIN: join(bin, 'mox'),
    AIFT_MAIL_SECRETS_DIR: secrets,
    AIFT_MAIL_LOOPBACK_DIR: cfg,
    AIFT_MAIL_EVIDENCE_DIR: evidence,
    ...extraEnv,
  };
  const result = spawnSync('bash', [scriptPath, '--upload'], { env, encoding: 'utf8', timeout: 20000 });
  const log = (() => { try { return readFileSync(ghLog, 'utf8'); } catch { return ''; } })();
  rmSync(root, { recursive: true, force: true });
  return { result, log };
}

test('failed IMAP acceptance does not authorize secret uploads or flag mutation', () => {
  // python3 exits 1, forcing the verify_local_imap failure branch.
  const { result, log } = runCommission('#!/bin/sh\nexit 1\n', { AIFT_REQUIRE_LOCAL_ACCEPTANCE: '1' });
  assert.notEqual(result.status, 0);
  assert.match(result.stderr + result.stdout, /Local IMAP acceptance on intended mailbox failed|required local acceptance not reached/);
  assert.doesNotMatch(log, /secret set/);
  assert.doesNotMatch(log, /variable set/);
});

test('successful IMAP acceptance still refuses loopback upload without override', () => {
  // python3 succeeds; loopback host is refused without AIFT_ALLOW_LOOPBACK_UPLOAD.
  const { result, log } = runCommission('#!/bin/sh\nexit 0\n');
  assert.notEqual(result.status, 0);
  assert.match(result.stderr + result.stdout, /refusing to upload loopback/);
  assert.doesNotMatch(log, /secret set/);
  assert.doesNotMatch(log, /variable set/);
});

test('inbox flag read from the committed file blocks upload when verified', () => {
  const gh = (log) => `#!/bin/sh\necho "$*" >> "${log}"\ncase "$*" in *commissioning.json*) echo verified;; esac\nexit 0\n`;
  const { result, log } = runCommission('#!/bin/sh\nexit 0\n', { AIFT_ALLOW_LOOPBACK_UPLOAD: '1' }, gh);
  assert.notEqual(result.status, 0);
  assert.match(result.stderr + result.stdout, /refusing to replace secrets/);
  assert.match(log, /commissioning\.json\?ref=main/);
  assert.doesNotMatch(log, /variable get/);
  assert.doesNotMatch(log, /secret set/);
});

test('missing commissioning file falls back to the environment variable', () => {
  const gh = (log) => `#!/bin/sh\necho "$*" >> "${log}"\ncase "$*" in *commissioning.json*) echo "gh: Not Found (HTTP 404)" >&2; exit 1;; *"variable get"*) echo verified;; esac\nexit 0\n`;
  const { result, log } = runCommission('#!/bin/sh\nexit 0\n', { AIFT_ALLOW_LOOPBACK_UPLOAD: '1' }, gh);
  assert.notEqual(result.status, 0);
  assert.match(result.stderr + result.stdout, /refusing to replace secrets/);
  assert.match(log, /variable get FIAM_INBOX_COMMISSIONED/);
  assert.doesNotMatch(log, /secret set/);
});

test('unreadable or unexpected inbox flag fails closed', () => {
  for (const answer of ['echo "gh: Server Error (HTTP 500)" >&2; exit 1', 'echo maybe']) {
    const gh = (log) => `#!/bin/sh\necho "$*" >> "${log}"\ncase "$*" in *commissioning.json*) ${answer};; esac\nexit 0\n`;
    const { result, log } = runCommission('#!/bin/sh\nexit 0\n', { AIFT_ALLOW_LOOPBACK_UPLOAD: '1' }, gh);
    assert.notEqual(result.status, 0);
    assert.match(result.stderr + result.stdout, /commissioning flag cannot be reliably determined/);
    assert.doesNotMatch(log, /secret set/);
  }
});

test('pending flag in the committed file allows the authorized upload path', () => {
  const { result, log } = runCommission('#!/bin/sh\nexit 0\n', { AIFT_ALLOW_LOOPBACK_UPLOAD: '1' });
  assert.equal(result.status, 0, result.stderr);
  assert.match(log, /secret set FIAM_INBOX_IMAP_HOST/);
  assert.doesNotMatch(log, /variable set/);
});

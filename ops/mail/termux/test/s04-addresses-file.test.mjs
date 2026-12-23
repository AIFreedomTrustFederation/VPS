import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync, mkdtempSync, statSync, readdirSync, rmSync } from 'node:fs';
import { execFileSync } from 'node:child_process';
import { tmpdir } from 'node:os';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';

const here = dirname(fileURLToPath(import.meta.url));
const script = readFileSync(join(here, '../../scripts/aift-mail-commission-fiam.sh'), 'utf8');

function extractFunction(name) {
  const start = script.indexOf(`${name}() {`);
  assert.ok(start >= 0, `${name} is defined`);
  const end = script.indexOf('\n}\n', start);
  assert.ok(end > start, `${name} is closed`);
  return script.slice(start, end + 3);
}

const DOMAIN = 'mail.aifreedomtrust.com';
const ADDRESSES = Array.from({ length: 6 }, (_, i) => `fiam-acceptance-0${i + 1}@${DOMAIN}`).join(',');

function run(dir) {
  const body = `set -euo pipefail\nsay() { :; }\nSECRETS_DIR="$1"\nADDRESSES="$2"\n${extractFunction('write_addresses_file')}\nwrite_addresses_file\n`;
  execFileSync('bash', ['-c', body, 'bash', dir, ADDRESSES], { stdio: 'pipe' });
}

test('addresses file is written after ADDRESSES is set', () => {
  const defined = script.indexOf('ADDRESSES="fiam-acceptance-01@');
  const called = script.indexOf('\nwrite_addresses_file\n');
  assert.ok(defined >= 0 && called > defined);
});

test('addresses file is owner-only and lists the six Federation addresses', () => {
  const dir = mkdtempSync(join(tmpdir(), 'fiam-addr-'));
  try {
    run(dir);
    const path = join(dir, 'fiam-acceptance-addresses');
    assert.equal(statSync(path).mode & 0o777, 0o600);
    const lines = readFileSync(path, 'utf8').trim().split('\n');
    assert.deepEqual(lines, ADDRESSES.split(','));
    assert.ok(lines.every((a) => a.endsWith(`@${DOMAIN}`)));
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

test('rerun replaces the file in place and leaves no temporary files', () => {
  const dir = mkdtempSync(join(tmpdir(), 'fiam-addr-'));
  try {
    run(dir);
    run(dir);
    assert.deepEqual(readdirSync(dir), ['fiam-acceptance-addresses']);
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

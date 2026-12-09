// Pins the vendored gateway producer to the exact upstream blob, so a silent
// edit to the fixture cannot make the compatibility tests meaningless.
import test from 'node:test';
import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { readFileSync } from 'node:fs';

const UPSTREAM_BLOB = 'ee7db4681ecc002a55b7c50ec0f64766798af668';

test('vendored email.mjs is byte-identical to gateway blob ee7db468 (commit 5a32417)', () => {
  const bytes = readFileSync(new URL('./fixtures/gateway/email.mjs', import.meta.url));
  const blob = createHash('sha1').update(`blob ${bytes.length}\0`).update(bytes).digest('hex');
  assert.equal(blob, UPSTREAM_BLOB);
});

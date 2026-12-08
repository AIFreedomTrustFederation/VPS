// Pins the vendored gateway producer to the exact upstream blob, so a silent
// edit to the fixture cannot make the compatibility tests meaningless.
import test from 'node:test';
import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { readFileSync } from 'node:fs';

const UPSTREAM_BLOB = 'c52fecdd2819da725b8ffa286e2c4fbe9c3212da';

test('vendored email.mjs is byte-identical to gateway blob c52fecdd (commit f1328fe)', () => {
  const bytes = readFileSync(new URL('./fixtures/gateway/email.mjs', import.meta.url));
  const blob = createHash('sha1').update(`blob ${bytes.length}\0`).update(bytes).digest('hex');
  assert.equal(blob, UPSTREAM_BLOB);
});

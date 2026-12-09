// Pins the vendored gateway producer to the exact upstream blob, so a silent
// edit to the fixture cannot make the compatibility tests meaningless.
import test from 'node:test';
import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { readFileSync } from 'node:fs';

const UPSTREAM_BLOB = 'e80bc9c796a006a1733a6c8075365a3c343f13e5';

test('vendored email.mjs is byte-identical to gateway blob e80bc9c7 (commit ab8d710)', () => {
  const bytes = readFileSync(new URL('./fixtures/gateway/email.mjs', import.meta.url));
  const blob = createHash('sha1').update(`blob ${bytes.length}\0`).update(bytes).digest('hex');
  assert.equal(blob, UPSTREAM_BLOB);
});

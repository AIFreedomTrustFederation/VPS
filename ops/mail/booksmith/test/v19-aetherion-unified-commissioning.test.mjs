import { test } from 'node:test';
import assert from 'node:assert/strict';
import { runUnifiedLocalCommissioning } from '../../scripts/aift-mail-unified-commissioning-verify.mjs';
import { verifyCommissioningReceipt } from '../../commissioning/lease-receipt.mjs';

test('delivers Aetherion Second Genesis PDF and EPUB over real loopback SMTP/MIME with verified SHA-256 and Ed25519 receipt', async () => {
  const commitSha = '343c1935e361d7520c89bb354603b9f73f36c2bf';
  const { signedReceipt, verification } = await runUnifiedLocalCommissioning({ expectedHeadCommit: commitSha });

  assert.equal(verification.verified, true);
  assert.equal(verification.acceptanceBoundary, 'LOCAL_ISOLATED_PRIVATE_COMMISSIONING_ONLY');
  assert.equal(signedReceipt.payload.evidence.publicInternetDeliveryVerified, false);
  assert.equal(signedReceipt.payload.evidence.deliveries.length, 2);

  const pdf = signedReceipt.payload.evidence.deliveries.find((d) => d.fileName === 'Aetherion_Second_Genesis.pdf');
  const epub = signedReceipt.payload.evidence.deliveries.find((d) => d.fileName === 'Aetherion_Second_Genesis.epub');
  assert.equal(pdf?.contentType, 'application/pdf');
  assert.equal(pdf?.sha256Match, true);
  assert.equal(epub?.contentType, 'application/epub+zip');
  assert.equal(epub?.sha256Match, true);
  assert.equal(signedReceipt.payload.evidence.auditChain.verified, true);
  assert.equal(signedReceipt.contentDigest.isDigitalSignature, false);
  assert.equal(signedReceipt.digitalSignature.isDigitalSignature, true);
  assert.equal(signedReceipt.digitalSignature.algorithm, 'ed25519');

  // Confirm local receipt cannot be upgraded into public production acceptance without public readback
  assert.throws(
    () => verifyCommissioningReceipt(signedReceipt, { expectedHeadCommit: commitSha, requirePublicProduction: true }),
    /public_production_acceptance_required/,
  );
});

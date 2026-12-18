import { test } from 'node:test';
import assert from 'node:assert/strict';
import {
  MAX_LEASE_TTL_SECONDS,
  createMonolithic0deLease,
  assertLeaseValid,
  generateSigningKeyPair,
  signCommissioningReceipt,
  verifyCommissioningReceipt,
  LeaseReceiptError,
} from '../lease-receipt.mjs';
import { assertCommissionedTransition, StateError } from '../state.mjs';

const SAMPLE_SHA = '343c1935e361d7520c89bb354603b9f73f36c2bf';

test('enforces 600-second max Monolithic0de lease TTL, exact commit SHA, fencing and replay nonces', () => {
  const issuedAt = '2026-12-18T12:00:00.000Z';
  const lease = createMonolithic0deLease({
    targetRepo: 'AIFreedomTrustFederation/VPS',
    headBranch: 'feat/federation-mail-unified-commissioning',
    expectedHeadCommit: SAMPLE_SHA,
    steward: 'aifreedomtrust@gmail.com',
    fencingToken: 7,
    ttlSeconds: MAX_LEASE_TTL_SECONDS,
    issuedAt,
  });

  assert.equal(lease.ttlSeconds, 600);
  const usedNonces = new Set();
  assert.equal(assertLeaseValid(lease, { expectedHeadCommit: SAMPLE_SHA, minFencingToken: 7, usedNonces, consumeNonce: true, now: '2026-12-18T12:05:00.000Z' }), true);

  // Replayed nonce fails closed
  assert.throws(() => assertLeaseValid(lease, { expectedHeadCommit: SAMPLE_SHA, usedNonces, now: '2026-12-18T12:05:01.000Z' }), /lease_nonce_replayed/);
  // Expired after 600s fails closed
  assert.throws(() => assertLeaseValid(lease, { expectedHeadCommit: SAMPLE_SHA, now: '2026-12-18T12:10:01.000Z' }), /lease_expired/);
  // Revoked mid-flight fails closed
  assert.throws(() => assertLeaseValid(lease, { expectedHeadCommit: SAMPLE_SHA, revokedLeaseIds: new Set([lease.leaseId]), now: '2026-12-18T12:01:00.000Z' }), /lease_revoked/);
  // Commit mismatch fails closed
  assert.throws(() => assertLeaseValid(lease, { expectedHeadCommit: 'a'.repeat(40), now: '2026-12-18T12:01:00.000Z' }), /lease_commit_mismatch/);
  // TTL > 600s rejected at creation
  assert.throws(() => createMonolithic0deLease({
    targetRepo: 'AIFreedomTrustFederation/VPS',
    headBranch: 'feat/federation-mail-unified-commissioning',
    expectedHeadCommit: SAMPLE_SHA,
    steward: 'aifreedomtrust@gmail.com',
    fencingToken: 8,
    ttlSeconds: 601,
  }), LeaseReceiptError);
});

test('signs and verifies real Ed25519 commissioning receipts distinct from SHA-256 content digests', () => {
  const keys = generateSigningKeyPair({ custody: 'ephemeral-local-test-key' });
  const issuedAt = '2026-12-18T12:00:00.000Z';
  const lease = createMonolithic0deLease({
    targetRepo: 'AIFreedomTrustFederation/VPS',
    headBranch: 'feat/federation-mail-unified-commissioning',
    expectedHeadCommit: SAMPLE_SHA,
    steward: 'aifreedomtrust@gmail.com',
    fencingToken: 9,
    ttlSeconds: 300,
    issuedAt,
  });

  const receipt = signCommissioningReceipt(
    { expectedHeadCommit: SAMPLE_SHA, deliveries: [{ fileName: 'aetherion.pdf', sha256Match: true }] },
    {
      lease,
      privateKeyPem: keys.privateKeyPem,
      publicKeyPem: keys.publicKeyPem,
      keyCustody: keys.keyCustody,
      acceptanceBoundary: 'LOCAL_ISOLATED_PRIVATE_COMMISSIONING_ONLY',
      now: '2026-12-18T12:01:00.000Z',
    },
  );

  assert.equal(receipt.contentDigest.algorithm, 'sha256');
  assert.equal(receipt.contentDigest.isDigitalSignature, false);
  assert.equal(receipt.digitalSignature.algorithm, 'ed25519');
  assert.equal(receipt.digitalSignature.isDigitalSignature, true);

  const verified = verifyCommissioningReceipt(receipt, {
    expectedHeadCommit: SAMPLE_SHA,
    trustedPublicKeyPem: keys.publicKeyPem,
  });
  assert.equal(verified.verified, true);
  assert.equal(verified.acceptanceBoundary, 'LOCAL_ISOLATED_PRIVATE_COMMISSIONING_ONLY');

  // Tampering fails closed
  const tampered = structuredClone(receipt);
  tampered.payload.evidence.deliveries[0].fileName = 'tampered.pdf';
  assert.throws(() => verifyCommissioningReceipt(tampered, { expectedHeadCommit: SAMPLE_SHA }), /content_digest_mismatch/);

  // Local isolated receipt cannot satisfy public production transition
  assert.throws(() => assertCommissionedTransition('ACCEPTED', 'COMMISSIONED', {
    lease,
    expectedHeadCommit: SAMPLE_SHA,
    receipt,
    trustedPublicKeyPem: keys.publicKeyPem,
    now: '2026-12-18T12:01:30.000Z',
  }), /public_production_acceptance_required/);
});

test('requires public readback and independent non-author reviewer for COMMISSIONED transition', () => {
  const keys = generateSigningKeyPair({ custody: 'operator-ed25519-key' });
  const issuedAt = '2026-12-18T12:00:00.000Z';
  const lease = createMonolithic0deLease({
    targetRepo: 'AIFreedomTrustFederation/VPS',
    headBranch: 'feat/federation-mail-unified-commissioning',
    expectedHeadCommit: SAMPLE_SHA,
    steward: 'aifreedomtrust@gmail.com',
    fencingToken: 10,
    ttlSeconds: 600,
    issuedAt,
  });

  // Self-approval fails closed
  assert.throws(() => signCommissioningReceipt({
    expectedHeadCommit: SAMPLE_SHA,
    publicReadbackEvidence: { publicMxVerified: true, ptrForwardConfirmed: true, tlsVerified: true, imapReadbackVerified: true },
    independentAcceptance: { author: 'studio-ai', reviewer: 'studio-ai', approvedAt: '2026-12-18T12:02:00.000Z' },
  }, {
    lease,
    privateKeyPem: keys.privateKeyPem,
    publicKeyPem: keys.publicKeyPem,
    acceptanceBoundary: 'PUBLIC_PRODUCTION_READBACK_VERIFIED',
    now: '2026-12-18T12:02:00.000Z',
  }), /independent_reviewer_must_differ_from_author/);

  // Distinct independent reviewer + complete public readback succeeds
  const prodReceipt = signCommissioningReceipt({
    expectedHeadCommit: SAMPLE_SHA,
    publicReadbackEvidence: { publicMxVerified: true, ptrForwardConfirmed: true, tlsVerified: true, imapReadbackVerified: true },
    independentAcceptance: { author: 'studio-ai', reviewer: 'founder-steward', approvedAt: '2026-12-18T12:02:00.000Z' },
  }, {
    lease,
    privateKeyPem: keys.privateKeyPem,
    publicKeyPem: keys.publicKeyPem,
    acceptanceBoundary: 'PUBLIC_PRODUCTION_READBACK_VERIFIED',
    now: '2026-12-18T12:02:00.000Z',
  });

  const ev = assertCommissionedTransition('ACCEPTED', 'COMMISSIONED', {
    lease,
    expectedHeadCommit: SAMPLE_SHA,
    receipt: prodReceipt,
    trustedPublicKeyPem: keys.publicKeyPem,
    now: '2026-12-18T12:03:00.000Z',
  });
  assert.equal(ev.to, 'COMMISSIONED');
  assert.equal(ev.detail.receiptVerified, true);

  // Missing receipt on COMMISSIONED transition fails closed
  assert.throws(() => assertCommissionedTransition('ACCEPTED', 'COMMISSIONED', {
    lease,
    expectedHeadCommit: SAMPLE_SHA,
    now: '2026-12-18T12:03:00.000Z',
  }), StateError);
});

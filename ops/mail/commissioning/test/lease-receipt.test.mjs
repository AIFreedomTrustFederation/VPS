import { test } from 'node:test';
import assert from 'node:assert/strict';
import { mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import {
  MAX_LEASE_TTL_SECONDS, createDurableAuthorityStore, createMonolithic0deLease,
  createSignedReviewerAssertion, computePublicEvidenceBundleSha256, assertLeaseValid,
  generateSigningKeyPair, signCommissioningReceipt, verifyCommissioningReceipt, LeaseReceiptError,
} from '../lease-receipt.mjs';
import { assertCommissionedTransition, transition, reduce, StateError } from '../state.mjs';

const SAMPLE_SHA = '5c76dcbe08c801311aeca8ca622485a5f94f761b';
const PDF_SHA = '72485fba38c27cb584bd5b0627a33d21853af6f031e21083997368adbb31c0dd';
const EPUB_SHA = '040dc00281edba645bc8eb9081e043724efaf3c849a5b26b4115cab580f235af';
const TLS_FP = 'a'.repeat(64);

function buildValidPublicEvidence(reviewerKeys, { commit = SAMPLE_SHA, author = 'studio-ai', reviewer = 'founder-steward', approvedAt = '2026-12-18T12:02:00.000Z' } = {}) {
  const pubBase = {
    publicMxVerified: true, ptrForwardConfirmed: true, tlsVerified: true, tlsCertFingerprintSha256: TLS_FP,
    imapReadbackVerified: true, smtpExternalDeliveryVerified: true, antiRelayVerified: true, scannerFailClosedVerified: true, queueRecoveryVerified: true,
    artifactDeliveries: [
      { fileName: 'Aetherion_Second_Genesis.pdf', contentType: 'application/pdf', sourceSha256: PDF_SHA, retrievedSha256: PDF_SHA, sha256Match: true, mailboxUid: 101 },
      { fileName: 'Aetherion_Second_Genesis.epub', contentType: 'application/epub+zip', sourceSha256: EPUB_SHA, retrievedSha256: EPUB_SHA, sha256Match: true, mailboxUid: 102 },
    ],
  };
  const evidenceBundleSha256 = computePublicEvidenceBundleSha256(pubBase);
  const independentAcceptance = createSignedReviewerAssertion({
    expectedHeadCommit: commit, author, reviewer, approvedAt, evidenceBundleSha256,
    reviewerPrivateKeyPem: reviewerKeys.privateKeyPem, reviewerPublicKeyPem: reviewerKeys.publicKeyPem, reviewerKeyId: reviewerKeys.keyId,
  });
  return { expectedHeadCommit: commit, publicReadbackEvidence: { ...pubBase, evidenceBundleSha256 }, independentAcceptance };
}

test('V20.2 happy path: pinned issuer + receipt + reviewer keys and durable store authorize COMMISSIONED', () => {
  const dir = mkdtempSync(join(tmpdir(), 'aift-v20-auth-'));
  try {
    const storePath = join(dir, 'authority.json');
    const store = createDurableAuthorityStore(storePath);
    const issuerKeys = generateSigningKeyPair({ custody: 'canonical-monolithic0de-issuer' });
    const receiptKeys = generateSigningKeyPair({ custody: 'commissioning-signer' });
    const reviewerKeys = generateSigningKeyPair({ custody: 'independent-reviewer' });
    const lease = createMonolithic0deLease({
      targetRepo: 'AIFreedomTrustFederation/VPS', headBranch: 'feat/federation-mail-unified-commissioning', expectedHeadCommit: SAMPLE_SHA,
      resource: 'federation:mail:mail.aifreedomtrust.com', principal: 'steward:aift-commissioning', steward: 'aifreedomtrust@gmail.com',
      scope: 'federation.mail.commissioning', fencingToken: 1, ttlSeconds: MAX_LEASE_TTL_SECONDS, issuedAt: '2026-12-18T12:00:00.000Z',
      issuerPrivateKeyPem: issuerKeys.privateKeyPem, issuerPublicKeyPem: issuerKeys.publicKeyPem, issuerKeyId: issuerKeys.keyId,
    });
    const evidence = buildValidPublicEvidence(reviewerKeys);
    const receipt = signCommissioningReceipt(evidence, {
      lease, privateKeyPem: receiptKeys.privateKeyPem, publicKeyPem: receiptKeys.publicKeyPem, keyCustody: receiptKeys.keyCustody,
      acceptanceBoundary: 'PUBLIC_PRODUCTION_READBACK_VERIFIED', pinnedIssuerPublicKeys: [issuerKeys.publicKeyPem],
      pinnedReviewerPublicKeys: [reviewerKeys.publicKeyPem], durableStore: store, now: '2026-12-18T12:02:00.000Z',
    });
    const ev = assertCommissionedTransition('ACCEPTED', 'COMMISSIONED', {
      lease, expectedHeadCommit: SAMPLE_SHA, expectedTargetRepo: 'AIFreedomTrustFederation/VPS',
      expectedResource: 'federation:mail:mail.aifreedomtrust.com', expectedScope: 'federation.mail.commissioning',
      expectedPrincipal: 'steward:aift-commissioning', receipt, pinnedReceiptPublicKeys: [receiptKeys.publicKeyPem],
      pinnedIssuerPublicKeys: [issuerKeys.publicKeyPem], pinnedReviewerPublicKeys: [reviewerKeys.publicKeyPem],
      durableStore: store, now: '2026-12-18T12:03:00.000Z',
    });
    assert.equal(ev.to, 'COMMISSIONED');
    const restartedStore = createDurableAuthorityStore(storePath);
    assert.throws(() => assertCommissionedTransition('ACCEPTED', 'COMMISSIONED', {
      lease, expectedHeadCommit: SAMPLE_SHA, receipt, pinnedReceiptPublicKeys: [receiptKeys.publicKeyPem],
      pinnedIssuerPublicKeys: [issuerKeys.publicKeyPem], pinnedReviewerPublicKeys: [reviewerKeys.publicKeyPem],
      durableStore: restartedStore, now: '2026-12-18T12:03:05.000Z',
    }), /lease_nonce_replayed/);
    const nextLease = createMonolithic0deLease({
      targetRepo: 'AIFreedomTrustFederation/VPS', headBranch: 'feat/federation-mail-unified-commissioning', expectedHeadCommit: SAMPLE_SHA,
      steward: 'aifreedomtrust@gmail.com', fencingToken: 2, ttlSeconds: 300, issuedAt: '2026-12-18T12:00:00.000Z',
      issuerPrivateKeyPem: issuerKeys.privateKeyPem, issuerPublicKeyPem: issuerKeys.publicKeyPem,
    });
    assert.throws(() => assertLeaseValid(nextLease, {
      expectedHeadCommit: SAMPLE_SHA, pinnedIssuerPublicKeys: [issuerKeys.publicKeyPem],
      durableStore: restartedStore, now: '2026-12-18T12:01:00.000Z',
    }), /clock_rollback_detected/);
  } finally { rmSync(dir, { recursive: true, force: true }); }
});

test('V20.2 adversarial suite: every unauthorized/forged/mismatched commissioning attempt fails closed', () => {
  const dir = mkdtempSync(join(tmpdir(), 'aift-v20-adv-'));
  try {
    const store = createDurableAuthorityStore(join(dir, 'authority.json'));
    const issuerKeys = generateSigningKeyPair({ custody: 'canonical-issuer' });
    const rogueKeys = generateSigningKeyPair({ custody: 'rogue-attacker-key' });
    const receiptKeys = generateSigningKeyPair({ custody: 'commissioning-signer' });
    const reviewerKeys = generateSigningKeyPair({ custody: 'independent-reviewer' });
    const validLease = createMonolithic0deLease({
      targetRepo: 'AIFreedomTrustFederation/VPS', headBranch: 'feat/federation-mail-unified-commissioning', expectedHeadCommit: SAMPLE_SHA,
      resource: 'federation:mail:mail.aifreedomtrust.com', principal: 'steward:aift-commissioning', steward: 'aifreedomtrust@gmail.com',
      scope: 'federation.mail.commissioning', fencingToken: 5, ttlSeconds: 600, issuedAt: '2026-12-18T12:00:00.000Z',
      issuerPrivateKeyPem: issuerKeys.privateKeyPem, issuerPublicKeyPem: issuerKeys.publicKeyPem,
    });
    const evidence = buildValidPublicEvidence(reviewerKeys);
    const validReceipt = signCommissioningReceipt(evidence, {
      lease: validLease, privateKeyPem: receiptKeys.privateKeyPem, publicKeyPem: receiptKeys.publicKeyPem,
      acceptanceBoundary: 'PUBLIC_PRODUCTION_READBACK_VERIFIED', pinnedIssuerPublicKeys: [issuerKeys.publicKeyPem],
      pinnedReviewerPublicKeys: [reviewerKeys.publicKeyPem], now: '2026-12-18T12:02:00.000Z',
    });
    assert.throws(() => verifyCommissioningReceipt(validReceipt, { expectedHeadCommit: SAMPLE_SHA, pinnedIssuerPublicKeys: [issuerKeys.publicKeyPem], pinnedReviewerPublicKeys: [reviewerKeys.publicKeyPem], requirePublicProduction: true }), /pinned_receipt_trust_root_required/);
    const rogueReceipt = signCommissioningReceipt(evidence, { lease: validLease, privateKeyPem: rogueKeys.privateKeyPem, publicKeyPem: rogueKeys.publicKeyPem, acceptanceBoundary: 'PUBLIC_PRODUCTION_READBACK_VERIFIED', pinnedIssuerPublicKeys: [issuerKeys.publicKeyPem], pinnedReviewerPublicKeys: [reviewerKeys.publicKeyPem], now: '2026-12-18T12:02:00.000Z' });
    assert.throws(() => verifyCommissioningReceipt(rogueReceipt, { expectedHeadCommit: SAMPLE_SHA, pinnedReceiptPublicKeys: [receiptKeys.publicKeyPem], pinnedIssuerPublicKeys: [issuerKeys.publicKeyPem], pinnedReviewerPublicKeys: [reviewerKeys.publicKeyPem], requirePublicProduction: true }), /trusted_key_fingerprint_mismatch/);
    const unsignedLease = createMonolithic0deLease({ targetRepo: 'AIFreedomTrustFederation/VPS', headBranch: 'feat/federation-mail-unified-commissioning', expectedHeadCommit: SAMPLE_SHA, steward: 'aifreedomtrust@gmail.com', fencingToken: 6, ttlSeconds: 300, issuedAt: '2026-12-18T12:00:00.000Z' });
    assert.throws(() => assertLeaseValid(unsignedLease, { expectedHeadCommit: SAMPLE_SHA, pinnedIssuerPublicKeys: [issuerKeys.publicKeyPem], requireCanonicalIssuerSignature: true, now: '2026-12-18T12:01:00.000Z' }), /lease_canonical_issuer_signature_required/);
    const rogueLease = createMonolithic0deLease({ targetRepo: 'AIFreedomTrustFederation/VPS', headBranch: 'feat/federation-mail-unified-commissioning', expectedHeadCommit: SAMPLE_SHA, steward: 'aifreedomtrust@gmail.com', fencingToken: 6, ttlSeconds: 300, issuedAt: '2026-12-18T12:00:00.000Z', issuerPrivateKeyPem: rogueKeys.privateKeyPem, issuerPublicKeyPem: rogueKeys.publicKeyPem });
    assert.throws(() => assertLeaseValid(rogueLease, { expectedHeadCommit: SAMPLE_SHA, pinnedIssuerPublicKeys: [issuerKeys.publicKeyPem], requireCanonicalIssuerSignature: true, now: '2026-12-18T12:01:00.000Z' }), /lease_issuer_key_untrusted/);
    assert.throws(() => assertLeaseValid(validLease, { expectedResource: 'federation:mail:other.example', now: '2026-12-18T12:01:00.000Z' }), /lease_resource_mismatch/);
    assert.throws(() => assertLeaseValid(validLease, { expectedScope: 'federation.dns.write', now: '2026-12-18T12:01:00.000Z' }), /lease_scope_mismatch/);
    assert.throws(() => assertLeaseValid(validLease, { expectedPrincipal: 'agent:other', now: '2026-12-18T12:01:00.000Z' }), /lease_principal_mismatch/);
    assert.throws(() => assertLeaseValid(validLease, { expectedHeadCommit: 'b'.repeat(40), now: '2026-12-18T12:01:00.000Z' }), /lease_commit_mismatch/);
    assert.throws(() => assertLeaseValid(validLease, { expectedTargetRepo: 'AIFreedomTrustFederation/other', now: '2026-12-18T12:01:00.000Z' }), /lease_target_repo_mismatch/);
    const otherLease = createMonolithic0deLease({ targetRepo: 'AIFreedomTrustFederation/VPS', headBranch: 'feat/federation-mail-unified-commissioning', expectedHeadCommit: SAMPLE_SHA, steward: 'aifreedomtrust@gmail.com', fencingToken: 7, ttlSeconds: 600, issuedAt: '2026-12-18T12:00:00.000Z', issuerPrivateKeyPem: issuerKeys.privateKeyPem, issuerPublicKeyPem: issuerKeys.publicKeyPem });
    assert.throws(() => assertCommissionedTransition('ACCEPTED', 'COMMISSIONED', { lease: otherLease, expectedHeadCommit: SAMPLE_SHA, receipt: validReceipt, pinnedReceiptPublicKeys: [receiptKeys.publicKeyPem], pinnedIssuerPublicKeys: [issuerKeys.publicKeyPem], pinnedReviewerPublicKeys: [reviewerKeys.publicKeyPem], now: '2026-12-18T12:03:00.000Z' }), /receipt_lease_mismatch/);
    assert.throws(() => assertCommissionedTransition('ACCEPTED', 'COMMISSIONED', { lease: validLease, expectedHeadCommit: SAMPLE_SHA, receipt: validReceipt, pinnedReceiptPublicKeys: [receiptKeys.publicKeyPem], pinnedIssuerPublicKeys: [issuerKeys.publicKeyPem], pinnedReviewerPublicKeys: [reviewerKeys.publicKeyPem], now: '2026-12-18T12:10:01.000Z' }), /lease_expired/);
    store.revokeLease(validLease.leaseId);
    assert.throws(() => assertCommissionedTransition('ACCEPTED', 'COMMISSIONED', { lease: validLease, expectedHeadCommit: SAMPLE_SHA, receipt: validReceipt, pinnedReceiptPublicKeys: [receiptKeys.publicKeyPem], pinnedIssuerPublicKeys: [issuerKeys.publicKeyPem], pinnedReviewerPublicKeys: [reviewerKeys.publicKeyPem], durableStore: store, now: '2026-12-18T12:03:00.000Z' }), /lease_revoked/);
    const unsignedReviewEvidence = structuredClone(evidence);
    delete unsignedReviewEvidence.independentAcceptance.signature;
    assert.throws(() => signCommissioningReceipt(unsignedReviewEvidence, { lease: otherLease, privateKeyPem: receiptKeys.privateKeyPem, publicKeyPem: receiptKeys.publicKeyPem, acceptanceBoundary: 'PUBLIC_PRODUCTION_READBACK_VERIFIED', pinnedIssuerPublicKeys: [issuerKeys.publicKeyPem], pinnedReviewerPublicKeys: [reviewerKeys.publicKeyPem], now: '2026-12-18T12:02:00.000Z' }), /independent_reviewer_signature_required/);
    const fabricatedEvidence = structuredClone(evidence);
    fabricatedEvidence.publicReadbackEvidence.antiRelayVerified = false;
    assert.throws(() => signCommissioningReceipt(fabricatedEvidence, { lease: otherLease, privateKeyPem: receiptKeys.privateKeyPem, publicKeyPem: receiptKeys.publicKeyPem, acceptanceBoundary: 'PUBLIC_PRODUCTION_READBACK_VERIFIED', pinnedIssuerPublicKeys: [issuerKeys.publicKeyPem], pinnedReviewerPublicKeys: [reviewerKeys.publicKeyPem], now: '2026-12-18T12:02:00.000Z' }), /public_readback_incomplete/);
    assert.throws(() => transition('ACCEPTED', 'COMMISSIONED', 'direct_bypass'), /direct_commissioning_bypass_forbidden/);
    assert.throws(() => reduce([{ to: 'COMMISSIONED', event: 'direct_bypass' }], 'ACCEPTED'), /direct_commissioning_bypass_forbidden/);
    assert.throws(() => assertCommissionedTransition('ACCEPTED', 'COMMISSIONED', { lease: otherLease, expectedHeadCommit: SAMPLE_SHA, now: '2026-12-18T12:03:00.000Z' }), StateError);
    assert.throws(() => createMonolithic0deLease({ targetRepo: 'AIFreedomTrustFederation/VPS', headBranch: 'feat/federation-mail-unified-commissioning', expectedHeadCommit: SAMPLE_SHA, steward: 'aifreedomtrust@gmail.com', fencingToken: 8, ttlSeconds: 601 }), LeaseReceiptError);
  } finally { rmSync(dir, { recursive: true, force: true }); }
});

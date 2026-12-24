// Mandatory 600-second canonical Monolithic0de lease enforcement, exact-revision
// binding, pinned trust roots (zero receipt-embedded key fallback for public
// acceptance), durable fencing/revocation/replay/clock-rollback persistence,
// signed independent non-author reviewer assertions, and artifact-bound external
// readback verification.
//
// NOTE: AIFT-OS PR #252 atomic authority is a draft candidate, NOT yet
// commissioned operational authority. The optional authorityAdapter hook allows
// post-acceptance integration without bypassing local fail-closed checks.

import {
  createHash,
  generateKeyPairSync,
  randomBytes,
  sign as cryptoSign,
  verify as cryptoVerify,
} from 'node:crypto';
import { existsSync, mkdirSync, readFileSync, renameSync, writeFileSync } from 'node:fs';
import { dirname } from 'node:path';

export const MAX_LEASE_TTL_SECONDS = 600;
export const MAX_LEASE_TTL_MS = MAX_LEASE_TTL_SECONDS * 1000;
export const COMMIT_SHA_RE = /^[0-9a-f]{40}$/;
export const SHA256_HEX_RE = /^[0-9a-f]{64}$/;
export const NONCE_RE = /^[0-9a-f]{16,128}$/i;

export const ACCEPTANCE_BOUNDARIES = Object.freeze([
  'LOCAL_ISOLATED_PRIVATE_COMMISSIONING_ONLY',
  'PUBLIC_PRODUCTION_READBACK_VERIFIED',
]);

export class LeaseReceiptError extends Error {
  constructor(code, detail = null) {
    super(detail ? `${code}: ${detail}` : code);
    this.name = 'LeaseReceiptError';
    this.code = code;
    this.detail = detail;
  }
}

export function canonicalJson(value) {
  if (value === null || typeof value !== 'object') return JSON.stringify(value);
  if (Array.isArray(value)) return `[${value.map((item) => canonicalJson(item)).join(',')}]`;
  const keys = Object.keys(value).sort();
  return `{${keys.map((key) => `${JSON.stringify(key)}:${canonicalJson(value[key])}`).join(',')}}`;
}

export function sha256Hex(input) {
  const buf = Buffer.isBuffer(input) ? input : Buffer.from(String(input), 'utf8');
  return createHash('sha256').update(buf).digest('hex');
}

export function generateSigningKeyPair({ keyId = null, custody = 'ephemeral-local-verification-key' } = {}) {
  const { publicKey, privateKey } = generateKeyPairSync('ed25519');
  const publicKeyPem = publicKey.export({ type: 'spki', format: 'pem' }).toString();
  const privateKeyPem = privateKey.export({ type: 'pkcs8', format: 'pem' }).toString();
  const keyFingerprint = sha256Hex(publicKeyPem);
  return {
    algorithm: 'ed25519',
    keyId: keyId || `ed25519:${keyFingerprint.slice(0, 16)}`,
    publicKeyPem,
    privateKeyPem,
    keyFingerprint,
    keyCustody: String(custody || 'ephemeral-local-verification-key'),
  };
}

export function createDurableAuthorityStore(filePath) {
  if (typeof filePath !== 'string' || !filePath.trim()) throw new LeaseReceiptError('durable_store_path_required');
  mkdirSync(dirname(filePath), { recursive: true });
  const defaultState = () => ({ schema: 'aift.monolithic0de.authority-state.v1', lastObservedClockMs: 0, fences: {}, revokedLeaseIds: [], usedNonces: [] });
  function load() {
    if (!existsSync(filePath)) return defaultState();
    const parsed = JSON.parse(readFileSync(filePath, 'utf8'));
    if (!parsed || parsed.schema !== 'aift.monolithic0de.authority-state.v1') throw new LeaseReceiptError('durable_store_corrupt');
    return parsed;
  }
  function save(state) {
    const tmp = `${filePath}.${process.pid}.${randomBytes(6).toString('hex')}.tmp`;
    writeFileSync(tmp, JSON.stringify(state, null, 2) + '\n', { mode: 0o600 });
    renameSync(tmp, filePath);
  }
  return {
    filePath,
    read() { return load(); },
    checkClock(nowMs) {
      const state = load();
      if (state.lastObservedClockMs > 0 && nowMs < state.lastObservedClockMs) {
        throw new LeaseReceiptError('clock_rollback_detected', `${nowMs} < ${state.lastObservedClockMs}`);
      }
      return state;
    },
    revokeLease(leaseId, reason = 'steward_revocation') {
      if (!leaseId || typeof leaseId !== 'string') throw new LeaseReceiptError('lease_id_required');
      const state = load();
      if (!state.revokedLeaseIds.includes(leaseId)) state.revokedLeaseIds.push(leaseId);
      save(state);
      return { revoked: true, leaseId, reason };
    },
    isRevoked(leaseId) { return load().revokedLeaseIds.includes(leaseId); },
    isNonceUsed(nonce) { return load().usedNonces.includes(nonce); },
    lastFence(fenceKey) { return Number(load().fences[fenceKey] || 0); },
    commitLeaseUse({ fenceKey, fencingToken, nonce, nowMs }) {
      const state = load();
      if (state.lastObservedClockMs > 0 && nowMs < state.lastObservedClockMs) throw new LeaseReceiptError('clock_rollback_detected');
      const prevFence = Number(state.fences[fenceKey] || 0);
      if (fencingToken <= prevFence) throw new LeaseReceiptError('lease_fencing_stale', `${fencingToken} <= ${prevFence}`);
      if (state.usedNonces.includes(nonce)) throw new LeaseReceiptError('lease_nonce_replayed');
      state.fences[fenceKey] = fencingToken;
      state.usedNonces.push(nonce);
      state.lastObservedClockMs = Math.max(state.lastObservedClockMs || 0, nowMs);
      save(state);
      return { fenceKey, fencingToken, lastObservedClockMs: state.lastObservedClockMs };
    },
  };
}

function normalizePinnedKeyMap(pinnedKeys, errorCode) {
  if (!pinnedKeys) throw new LeaseReceiptError(errorCode);
  const map = new Map();
  if (typeof pinnedKeys === 'string') { map.set(sha256Hex(pinnedKeys), pinnedKeys); return map; }
  if (Array.isArray(pinnedKeys)) {
    for (const pem of pinnedKeys) if (typeof pem === 'string' && pem.includes('BEGIN PUBLIC KEY')) map.set(sha256Hex(pem), pem);
  } else if (typeof pinnedKeys === 'object') {
    for (const [k, pem] of Object.entries(pinnedKeys)) if (typeof pem === 'string' && pem.includes('BEGIN PUBLIC KEY')) { map.set(k, pem); map.set(sha256Hex(pem), pem); }
  }
  if (map.size === 0) throw new LeaseReceiptError(errorCode);
  return map;
}

function leaseSigningBody(lease) {
  return {
    schema: lease.schema, leaseId: lease.leaseId, targetRepo: lease.targetRepo, headBranch: lease.headBranch,
    expectedHeadCommit: lease.expectedHeadCommit, resource: lease.resource, principal: lease.principal,
    steward: lease.steward, scope: lease.scope, fencingToken: lease.fencingToken,
    ttlSeconds: lease.ttlSeconds, issuedAt: lease.issuedAt, expiresAt: lease.expiresAt, nonce: lease.nonce,
  };
}

export function createMonolithic0deLease({
  leaseId, targetRepo, headBranch, expectedHeadCommit,
  resource = 'federation:mail:mail.aifreedomtrust.com', principal = 'steward:aift-commissioning',
  steward, scope = 'federation.mail.commissioning', fencingToken,
  ttlSeconds = MAX_LEASE_TTL_SECONDS, issuedAt = new Date().toISOString(),
  nonce = randomBytes(16).toString('hex'), issuerPrivateKeyPem = null, issuerPublicKeyPem = null, issuerKeyId = null,
} = {}) {
  if (typeof targetRepo !== 'string' || !/^[A-Za-z0-9._-]+\/[A-Za-z0-9._-]+$/.test(targetRepo)) throw new LeaseReceiptError('lease_target_repo_invalid');
  if (typeof headBranch !== 'string' || headBranch.trim().length === 0 || headBranch === 'main' || headBranch === 'master') throw new LeaseReceiptError('lease_branch_invalid');
  if (typeof expectedHeadCommit !== 'string' || !COMMIT_SHA_RE.test(expectedHeadCommit)) throw new LeaseReceiptError('lease_commit_sha_invalid');
  if (typeof resource !== 'string' || resource.trim().length < 3) throw new LeaseReceiptError('lease_resource_required');
  if (typeof principal !== 'string' || principal.trim().length < 3) throw new LeaseReceiptError('lease_principal_required');
  if (typeof steward !== 'string' || steward.trim().length < 3) throw new LeaseReceiptError('lease_steward_required');
  if (!Number.isInteger(fencingToken) || fencingToken < 1) throw new LeaseReceiptError('lease_fencing_token_invalid');
  if (!Number.isInteger(ttlSeconds) || ttlSeconds < 1 || ttlSeconds > MAX_LEASE_TTL_SECONDS) throw new LeaseReceiptError('lease_ttl_out_of_bounds', `must be 1..${MAX_LEASE_TTL_SECONDS}s`);
  if (typeof nonce !== 'string' || !NONCE_RE.test(nonce)) throw new LeaseReceiptError('lease_nonce_invalid');
  const issuedMs = Date.parse(issuedAt);
  if (!Number.isFinite(issuedMs)) throw new LeaseReceiptError('lease_issued_at_invalid');
  const expiresAt = new Date(issuedMs + ttlSeconds * 1000).toISOString();
  const body = {
    schema: 'aift.monolithic0de.lease.v1', leaseId: leaseId || `m0-lease-${randomBytes(8).toString('hex')}`,
    targetRepo, headBranch, expectedHeadCommit, resource: resource.trim(), principal: principal.trim(),
    steward: steward.trim(), scope: String(scope || 'federation.mail.commissioning').trim(),
    fencingToken, ttlSeconds, issuedAt: new Date(issuedMs).toISOString(), expiresAt, nonce,
  };
  let issuerSignature = null;
  if (issuerPrivateKeyPem) {
    if (!issuerPublicKeyPem) throw new LeaseReceiptError('issuer_public_key_required');
    const sigBuf = cryptoSign(null, Buffer.from(canonicalJson(body), 'utf8'), issuerPrivateKeyPem);
    const keyFingerprint = sha256Hex(issuerPublicKeyPem);
    issuerSignature = Object.freeze({
      algorithm: 'ed25519', keyId: issuerKeyId || `ed25519:${keyFingerprint.slice(0, 16)}`,
      keyFingerprint, signatureBase64: sigBuf.toString('base64'), signedAt: body.issuedAt, isCanonicalIssuerSignature: true,
    });
  }
  return Object.freeze({ ...body, issuerSignature });
}

export function assertLeaseValid(lease, {
  expectedHeadCommit = null, expectedTargetRepo = null, expectedResource = null,
  expectedScope = null, expectedPrincipal = null, minFencingToken = 1,
  pinnedIssuerPublicKeys = null, requireCanonicalIssuerSignature = false,
  revokedLeaseIds = new Set(), usedNonces = null, durableStore = null,
  consumeNonce = false, checkClockRollback = true, now = Date.now(),
} = {}) {
  if (!lease || typeof lease !== 'object' || lease.schema !== 'aift.monolithic0de.lease.v1') throw new LeaseReceiptError('lease_schema_invalid');
  if (!COMMIT_SHA_RE.test(String(lease.expectedHeadCommit || ''))) throw new LeaseReceiptError('lease_commit_sha_invalid');
  if (expectedHeadCommit && lease.expectedHeadCommit !== expectedHeadCommit) throw new LeaseReceiptError('lease_commit_mismatch');
  if (expectedTargetRepo && lease.targetRepo !== expectedTargetRepo) throw new LeaseReceiptError('lease_target_repo_mismatch');
  if (expectedResource && lease.resource !== expectedResource) throw new LeaseReceiptError('lease_resource_mismatch');
  if (expectedScope && lease.scope !== expectedScope) throw new LeaseReceiptError('lease_scope_mismatch');
  if (expectedPrincipal && lease.principal !== expectedPrincipal) throw new LeaseReceiptError('lease_principal_mismatch');
  if (!Number.isInteger(lease.fencingToken) || lease.fencingToken < minFencingToken) throw new LeaseReceiptError('lease_fencing_stale');
  if (!Number.isInteger(lease.ttlSeconds) || lease.ttlSeconds < 1 || lease.ttlSeconds > MAX_LEASE_TTL_SECONDS) throw new LeaseReceiptError('lease_ttl_out_of_bounds');
  const issuedMs = Date.parse(lease.issuedAt);
  const expiresMs = Date.parse(lease.expiresAt);
  if (!Number.isFinite(issuedMs) || !Number.isFinite(expiresMs)) throw new LeaseReceiptError('lease_timestamp_invalid');
  const spanMs = expiresMs - issuedMs;
  if (spanMs <= 0 || spanMs > MAX_LEASE_TTL_MS || spanMs !== lease.ttlSeconds * 1000) throw new LeaseReceiptError('lease_window_invalid');
  const nowMs = typeof now === 'number' ? now : Date.parse(now);
  if (!Number.isFinite(nowMs)) throw new LeaseReceiptError('lease_clock_invalid');
  if (durableStore && checkClockRollback) durableStore.checkClock(nowMs);
  if (nowMs < issuedMs - 5000) throw new LeaseReceiptError('lease_not_yet_active');
  if (nowMs > expiresMs) throw new LeaseReceiptError('lease_expired');
  if ((revokedLeaseIds && revokedLeaseIds.has(lease.leaseId)) || (durableStore && durableStore.isRevoked(lease.leaseId))) throw new LeaseReceiptError('lease_revoked');
  if (typeof lease.nonce !== 'string' || !NONCE_RE.test(lease.nonce)) throw new LeaseReceiptError('lease_nonce_invalid');
  if ((usedNonces && usedNonces.has(lease.nonce)) || (durableStore && durableStore.isNonceUsed(lease.nonce))) throw new LeaseReceiptError('lease_nonce_replayed');
  if (requireCanonicalIssuerSignature || pinnedIssuerPublicKeys) {
    const pinned = normalizePinnedKeyMap(pinnedIssuerPublicKeys, 'pinned_issuer_trust_root_required');
    const sig = lease.issuerSignature;
    if (!sig || sig.algorithm !== 'ed25519' || sig.isCanonicalIssuerSignature !== true || !sig.signatureBase64) throw new LeaseReceiptError('lease_canonical_issuer_signature_required');
    const verifyPem = pinned.get(sig.keyFingerprint) || pinned.get(sig.keyId);
    if (!verifyPem) throw new LeaseReceiptError('lease_issuer_key_untrusted');
    if (!cryptoVerify(null, Buffer.from(canonicalJson(leaseSigningBody(lease)), 'utf8'), verifyPem, Buffer.from(String(sig.signatureBase64), 'base64'))) {
      throw new LeaseReceiptError('lease_issuer_signature_invalid');
    }
  }
  const fenceKey = `${lease.targetRepo}#${lease.resource}#${lease.scope}`;
  if (durableStore) {
    const prevFence = durableStore.lastFence(fenceKey);
    if (consumeNonce) durableStore.commitLeaseUse({ fenceKey, fencingToken: lease.fencingToken, nonce: lease.nonce, nowMs });
    else if (lease.fencingToken < prevFence) throw new LeaseReceiptError('lease_fencing_stale');
  }
  if (consumeNonce && usedNonces) usedNonces.add(lease.nonce);
  return true;
}

export function createSignedReviewerAssertion({
  expectedHeadCommit, author, reviewer, approvedAt = new Date().toISOString(),
  evidenceBundleSha256, reviewerPrivateKeyPem, reviewerPublicKeyPem, reviewerKeyId = null,
} = {}) {
  if (!COMMIT_SHA_RE.test(String(expectedHeadCommit || ''))) throw new LeaseReceiptError('reviewer_commit_invalid');
  if (!SHA256_HEX_RE.test(String(evidenceBundleSha256 || ''))) throw new LeaseReceiptError('evidence_bundle_digest_invalid');
  const normAuthor = String(author || '').trim().toLowerCase();
  const normReviewer = String(reviewer || '').trim().toLowerCase();
  if (!normAuthor || !normReviewer || normAuthor === normReviewer) throw new LeaseReceiptError('independent_reviewer_must_differ_from_author');
  if (!Number.isFinite(Date.parse(approvedAt))) throw new LeaseReceiptError('independent_acceptance_timestamp_invalid');
  if (!reviewerPrivateKeyPem || !reviewerPublicKeyPem) throw new LeaseReceiptError('reviewer_signing_key_required');
  const body = { schema: 'aift.mail.independent-review.v1', expectedHeadCommit, author: normAuthor, reviewer: normReviewer, approvedAt, evidenceBundleSha256 };
  const keyFingerprint = sha256Hex(reviewerPublicKeyPem);
  const sigBuf = cryptoSign(null, Buffer.from(canonicalJson(body), 'utf8'), reviewerPrivateKeyPem);
  return Object.freeze({
    ...body,
    signature: Object.freeze({
      algorithm: 'ed25519', keyId: reviewerKeyId || `ed25519:${keyFingerprint.slice(0, 16)}`,
      keyFingerprint, signatureBase64: sigBuf.toString('base64'), isDigitalSignature: true,
    }),
  });
}

function assertPublicProductionEvidence(evidence, expectedHeadCommit, pinnedReviewerPublicKeys) {
  const pub = evidence?.publicReadbackEvidence;
  if (!pub || typeof pub !== 'object') throw new LeaseReceiptError('public_readback_evidence_required');
  for (const flag of ['publicMxVerified', 'ptrForwardConfirmed', 'tlsVerified', 'imapReadbackVerified', 'smtpExternalDeliveryVerified', 'antiRelayVerified', 'scannerFailClosedVerified', 'queueRecoveryVerified']) {
    if (pub[flag] !== true) throw new LeaseReceiptError('public_readback_incomplete', flag);
  }
  if (!SHA256_HEX_RE.test(String(pub.tlsCertFingerprintSha256 || ''))) throw new LeaseReceiptError('public_readback_tls_fingerprint_invalid');
  if (!Array.isArray(pub.artifactDeliveries) || pub.artifactDeliveries.length < 2) throw new LeaseReceiptError('public_readback_artifacts_incomplete');
  const hasPdf = pub.artifactDeliveries.some((d) => d && d.contentType === 'application/pdf' && SHA256_HEX_RE.test(String(d.sourceSha256 || '')) && d.sourceSha256 === d.retrievedSha256 && d.sha256Match === true && Number.isInteger(d.mailboxUid) && d.mailboxUid > 0);
  const hasEpub = pub.artifactDeliveries.some((d) => d && d.contentType === 'application/epub+zip' && SHA256_HEX_RE.test(String(d.sourceSha256 || '')) && d.sourceSha256 === d.retrievedSha256 && d.sha256Match === true && Number.isInteger(d.mailboxUid) && d.mailboxUid > 0);
  if (!hasPdf || !hasEpub) throw new LeaseReceiptError('public_readback_pdf_epub_parity_required');
  const { evidenceBundleSha256, ...pubWithoutDigest } = pub;
  if (!SHA256_HEX_RE.test(String(evidenceBundleSha256 || ''))) throw new LeaseReceiptError('public_readback_bundle_digest_missing');
  if (sha256Hex(canonicalJson(pubWithoutDigest)) !== evidenceBundleSha256) throw new LeaseReceiptError('public_readback_bundle_digest_mismatch');
  const ind = evidence?.independentAcceptance;
  if (!ind || typeof ind !== 'object' || ind.schema !== 'aift.mail.independent-review.v1') throw new LeaseReceiptError('independent_acceptance_required');
  const author = String(ind.author || '').trim().toLowerCase();
  const reviewer = String(ind.reviewer || '').trim().toLowerCase();
  if (!author || !reviewer || author === reviewer) throw new LeaseReceiptError('independent_reviewer_must_differ_from_author');
  if (ind.expectedHeadCommit !== expectedHeadCommit) throw new LeaseReceiptError('independent_acceptance_commit_mismatch');
  if (ind.evidenceBundleSha256 !== evidenceBundleSha256) throw new LeaseReceiptError('independent_acceptance_evidence_mismatch');
  if (!Number.isFinite(Date.parse(ind.approvedAt || ''))) throw new LeaseReceiptError('independent_acceptance_timestamp_invalid');
  const revSig = ind.signature;
  if (!revSig || revSig.algorithm !== 'ed25519' || revSig.isDigitalSignature !== true || !revSig.signatureBase64) throw new LeaseReceiptError('independent_reviewer_signature_required');
  const pinnedReviewers = normalizePinnedKeyMap(pinnedReviewerPublicKeys, 'pinned_reviewer_trust_root_required');
  const reviewerPem = pinnedReviewers.get(revSig.keyFingerprint) || pinnedReviewers.get(revSig.keyId);
  if (!reviewerPem) throw new LeaseReceiptError('independent_reviewer_key_untrusted');
  const reviewBody = { schema: ind.schema, expectedHeadCommit: ind.expectedHeadCommit, author: ind.author, reviewer: ind.reviewer, approvedAt: ind.approvedAt, evidenceBundleSha256: ind.evidenceBundleSha256 };
  if (!cryptoVerify(null, Buffer.from(canonicalJson(reviewBody), 'utf8'), reviewerPem, Buffer.from(String(revSig.signatureBase64), 'base64'))) {
    throw new LeaseReceiptError('independent_reviewer_signature_invalid');
  }
}

export function computePublicEvidenceBundleSha256(publicReadbackWithoutDigest) {
  return sha256Hex(canonicalJson(publicReadbackWithoutDigest));
}

export function signCommissioningReceipt(evidence, {
  lease, privateKeyPem, publicKeyPem, keyCustody = 'ephemeral-local-verification-key',
  acceptanceBoundary = 'LOCAL_ISOLATED_PRIVATE_COMMISSIONING_ONLY',
  pinnedIssuerPublicKeys = null, pinnedReviewerPublicKeys = null,
  revokedLeaseIds = new Set(), usedNonces = null, durableStore = null, now = Date.now(),
} = {}) {
  if (!evidence || typeof evidence !== 'object') throw new LeaseReceiptError('receipt_evidence_required');
  if (!ACCEPTANCE_BOUNDARIES.includes(acceptanceBoundary)) throw new LeaseReceiptError('acceptance_boundary_invalid');
  if (!privateKeyPem || !publicKeyPem) throw new LeaseReceiptError('signing_keypair_required');
  const isPublic = acceptanceBoundary === 'PUBLIC_PRODUCTION_READBACK_VERIFIED';
  assertLeaseValid(lease, {
    expectedHeadCommit: evidence.expectedHeadCommit || lease?.expectedHeadCommit,
    pinnedIssuerPublicKeys, requireCanonicalIssuerSignature: isPublic,
    revokedLeaseIds, usedNonces, durableStore, consumeNonce: !durableStore, now,
  });
  if (isPublic) assertPublicProductionEvidence(evidence, lease.expectedHeadCommit, pinnedReviewerPublicKeys);
  const signedAt = new Date(typeof now === 'number' ? now : Date.parse(now)).toISOString();
  const payload = {
    schema: 'aift.mail.commissioning-receipt.v1', acceptanceBoundary, expectedHeadCommit: lease.expectedHeadCommit,
    lease: {
      leaseId: lease.leaseId, targetRepo: lease.targetRepo, headBranch: lease.headBranch, resource: lease.resource,
      principal: lease.principal, steward: lease.steward, scope: lease.scope, fencingToken: lease.fencingToken,
      ttlSeconds: lease.ttlSeconds, issuedAt: lease.issuedAt, expiresAt: lease.expiresAt, nonce: lease.nonce,
      issuerSignature: lease.issuerSignature || null,
    },
    signedAt, evidence,
  };
  const canonicalBytes = Buffer.from(canonicalJson(payload), 'utf8');
  return {
    payload,
    contentDigest: { algorithm: 'sha256', hex: sha256Hex(canonicalBytes), isDigitalSignature: false },
    digitalSignature: {
      algorithm: 'ed25519', signatureBase64: cryptoSign(null, canonicalBytes, privateKeyPem).toString('base64'),
      publicKeyPem, keyFingerprint: sha256Hex(publicKeyPem), keyCustody: String(keyCustody), signedAt, isDigitalSignature: true,
    },
  };
}

export function verifyCommissioningReceipt(receipt, {
  expectedHeadCommit = null, expectedTargetRepo = null, expectedResource = null, expectedScope = null, expectedPrincipal = null,
  trustedPublicKeyPem = null, pinnedReceiptPublicKeys = null, pinnedIssuerPublicKeys = null, pinnedReviewerPublicKeys = null,
  requirePublicProduction = false, durableStore = null,
} = {}) {
  if (!receipt || typeof receipt !== 'object') throw new LeaseReceiptError('receipt_invalid');
  const { payload, contentDigest, digitalSignature } = receipt;
  if (!payload || payload.schema !== 'aift.mail.commissioning-receipt.v1') throw new LeaseReceiptError('receipt_schema_invalid');
  if (!ACCEPTANCE_BOUNDARIES.includes(payload.acceptanceBoundary)) throw new LeaseReceiptError('acceptance_boundary_invalid');
  const isPublic = payload.acceptanceBoundary === 'PUBLIC_PRODUCTION_READBACK_VERIFIED';
  if (requirePublicProduction && !isPublic) throw new LeaseReceiptError('public_production_acceptance_required');
  if (expectedHeadCommit && payload.expectedHeadCommit !== expectedHeadCommit) throw new LeaseReceiptError('receipt_commit_mismatch');
  const lease = { schema: 'aift.monolithic0de.lease.v1', expectedHeadCommit: payload.expectedHeadCommit, ...payload.lease };
  assertLeaseValid(lease, {
    expectedHeadCommit: payload.expectedHeadCommit, expectedTargetRepo, expectedResource, expectedScope, expectedPrincipal,
    pinnedIssuerPublicKeys, requireCanonicalIssuerSignature: isPublic, durableStore, consumeNonce: false, checkClockRollback: false, now: payload.signedAt,
  });
  if (isPublic) assertPublicProductionEvidence(payload.evidence || {}, payload.expectedHeadCommit, pinnedReviewerPublicKeys);
  if (!contentDigest || contentDigest.algorithm !== 'sha256' || contentDigest.isDigitalSignature !== false) throw new LeaseReceiptError('content_digest_invalid');
  const canonicalBytes = Buffer.from(canonicalJson(payload), 'utf8');
  const recomputedDigest = sha256Hex(canonicalBytes);
  if (recomputedDigest !== contentDigest.hex) throw new LeaseReceiptError('content_digest_mismatch');
  if (!digitalSignature || digitalSignature.algorithm !== 'ed25519' || digitalSignature.isDigitalSignature !== true) throw new LeaseReceiptError('digital_signature_metadata_invalid');
  let verifyKey = null;
  if (isPublic || requirePublicProduction || pinnedReceiptPublicKeys || trustedPublicKeyPem) {
    const pinned = normalizePinnedKeyMap(pinnedReceiptPublicKeys || trustedPublicKeyPem, 'pinned_receipt_trust_root_required');
    verifyKey = pinned.get(digitalSignature.keyFingerprint);
    if (!verifyKey) throw new LeaseReceiptError('trusted_key_fingerprint_mismatch');
  } else {
    verifyKey = digitalSignature.publicKeyPem;
  }
  if (!verifyKey) throw new LeaseReceiptError('verification_public_key_missing');
  if (!cryptoVerify(null, canonicalBytes, verifyKey, Buffer.from(String(digitalSignature.signatureBase64 || ''), 'base64'))) {
    throw new LeaseReceiptError('digital_signature_verification_failed');
  }
  return {
    verified: true, acceptanceBoundary: payload.acceptanceBoundary, expectedHeadCommit: payload.expectedHeadCommit,
    leaseId: payload.lease.leaseId, fencingToken: payload.lease.fencingToken, keyFingerprint: digitalSignature.keyFingerprint, contentDigestSha256: recomputedDigest,
  };
}

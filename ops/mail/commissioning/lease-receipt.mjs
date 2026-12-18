// Mandatory 600-second Monolithic0de lease enforcement, exact-revision binding,
// real Ed25519 signed commissioning receipts (distinct from SHA-256 content digests),
// and fail-closed independent non-author acceptance verification.

import {
  createHash,
  generateKeyPairSync,
  randomBytes,
  sign as cryptoSign,
  verify as cryptoVerify,
} from 'node:crypto';

export const MAX_LEASE_TTL_SECONDS = 600;
export const MAX_LEASE_TTL_MS = MAX_LEASE_TTL_SECONDS * 1000;
export const COMMIT_SHA_RE = /^[0-9a-f]{40}$/;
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
  if (value === null || typeof value !== 'object') {
    return JSON.stringify(value);
  }
  if (Array.isArray(value)) {
    return `[${value.map((item) => canonicalJson(item)).join(',')}]`;
  }
  const keys = Object.keys(value).sort();
  const entries = keys.map((key) => `${JSON.stringify(key)}:${canonicalJson(value[key])}`);
  return `{${entries.join(',')}}`;
}

export function sha256Hex(input) {
  const buf = Buffer.isBuffer(input) ? input : Buffer.from(String(input), 'utf8');
  return createHash('sha256').update(buf).digest('hex');
}

export function generateSigningKeyPair({ custody = 'ephemeral-local-verification-key' } = {}) {
  const { publicKey, privateKey } = generateKeyPairSync('ed25519');
  const publicKeyPem = publicKey.export({ type: 'spki', format: 'pem' }).toString();
  const privateKeyPem = privateKey.export({ type: 'pkcs8', format: 'pem' }).toString();
  const keyFingerprint = sha256Hex(publicKeyPem);
  return {
    algorithm: 'ed25519',
    publicKeyPem,
    privateKeyPem,
    keyFingerprint,
    keyCustody: String(custody || 'ephemeral-local-verification-key'),
  };
}

export function createMonolithic0deLease({
  leaseId,
  targetRepo,
  headBranch,
  expectedHeadCommit,
  steward,
  scope = 'federation.mail.commissioning',
  fencingToken,
  ttlSeconds = MAX_LEASE_TTL_SECONDS,
  issuedAt = new Date().toISOString(),
  nonce = randomBytes(16).toString('hex'),
} = {}) {
  if (typeof targetRepo !== 'string' || !/^[A-Za-z0-9._-]+\/[A-Za-z0-9._-]+$/.test(targetRepo)) {
    throw new LeaseReceiptError('lease_target_repo_invalid');
  }
  if (typeof headBranch !== 'string' || headBranch.trim().length === 0 || headBranch === 'main' || headBranch === 'master') {
    throw new LeaseReceiptError('lease_branch_invalid');
  }
  if (typeof expectedHeadCommit !== 'string' || !COMMIT_SHA_RE.test(expectedHeadCommit)) {
    throw new LeaseReceiptError('lease_commit_sha_invalid');
  }
  if (typeof steward !== 'string' || steward.trim().length < 3) {
    throw new LeaseReceiptError('lease_steward_required');
  }
  if (!Number.isInteger(fencingToken) || fencingToken < 1) {
    throw new LeaseReceiptError('lease_fencing_token_invalid');
  }
  if (!Number.isInteger(ttlSeconds) || ttlSeconds < 1 || ttlSeconds > MAX_LEASE_TTL_SECONDS) {
    throw new LeaseReceiptError('lease_ttl_out_of_bounds', `must be 1..${MAX_LEASE_TTL_SECONDS}s`);
  }
  if (typeof nonce !== 'string' || !NONCE_RE.test(nonce)) {
    throw new LeaseReceiptError('lease_nonce_invalid');
  }
  const issuedMs = Date.parse(issuedAt);
  if (!Number.isFinite(issuedMs)) {
    throw new LeaseReceiptError('lease_issued_at_invalid');
  }
  const expiresAt = new Date(issuedMs + ttlSeconds * 1000).toISOString();
  const id = leaseId || `m0-lease-${randomBytes(8).toString('hex')}`;

  return Object.freeze({
    schema: 'aift.monolithic0de.lease.v1',
    leaseId: id,
    targetRepo,
    headBranch,
    expectedHeadCommit,
    steward: steward.trim(),
    scope: String(scope || 'federation.mail.commissioning'),
    fencingToken,
    ttlSeconds,
    issuedAt: new Date(issuedMs).toISOString(),
    expiresAt,
    nonce,
  });
}

export function assertLeaseValid(lease, {
  expectedHeadCommit = null,
  minFencingToken = 1,
  revokedLeaseIds = new Set(),
  usedNonces = null,
  consumeNonce = false,
  now = Date.now(),
} = {}) {
  if (!lease || typeof lease !== 'object' || lease.schema !== 'aift.monolithic0de.lease.v1') {
    throw new LeaseReceiptError('lease_schema_invalid');
  }
  if (!COMMIT_SHA_RE.test(String(lease.expectedHeadCommit || ''))) {
    throw new LeaseReceiptError('lease_commit_sha_invalid');
  }
  if (expectedHeadCommit && lease.expectedHeadCommit !== expectedHeadCommit) {
    throw new LeaseReceiptError('lease_commit_mismatch', `${lease.expectedHeadCommit} != ${expectedHeadCommit}`);
  }
  if (!Number.isInteger(lease.fencingToken) || lease.fencingToken < minFencingToken) {
    throw new LeaseReceiptError('lease_fencing_stale');
  }
  if (!Number.isInteger(lease.ttlSeconds) || lease.ttlSeconds < 1 || lease.ttlSeconds > MAX_LEASE_TTL_SECONDS) {
    throw new LeaseReceiptError('lease_ttl_out_of_bounds');
  }
  const issuedMs = Date.parse(lease.issuedAt);
  const expiresMs = Date.parse(lease.expiresAt);
  if (!Number.isFinite(issuedMs) || !Number.isFinite(expiresMs)) {
    throw new LeaseReceiptError('lease_timestamp_invalid');
  }
  const spanMs = expiresMs - issuedMs;
  if (spanMs <= 0 || spanMs > MAX_LEASE_TTL_MS || spanMs !== lease.ttlSeconds * 1000) {
    throw new LeaseReceiptError('lease_window_invalid');
  }
  const nowMs = typeof now === 'number' ? now : Date.parse(now);
  if (!Number.isFinite(nowMs)) throw new LeaseReceiptError('lease_clock_invalid');
  if (nowMs < issuedMs - 5000) throw new LeaseReceiptError('lease_not_yet_active');
  if (nowMs > expiresMs) throw new LeaseReceiptError('lease_expired');
  if (revokedLeaseIds && revokedLeaseIds.has(lease.leaseId)) {
    throw new LeaseReceiptError('lease_revoked');
  }
  if (typeof lease.nonce !== 'string' || !NONCE_RE.test(lease.nonce)) {
    throw new LeaseReceiptError('lease_nonce_invalid');
  }
  if (usedNonces && usedNonces.has(lease.nonce)) {
    throw new LeaseReceiptError('lease_nonce_replayed');
  }
  if (consumeNonce && usedNonces) {
    usedNonces.add(lease.nonce);
  }
  return true;
}

function assertPublicProductionEvidence(payload) {
  const pub = payload.publicReadbackEvidence;
  if (!pub || typeof pub !== 'object') {
    throw new LeaseReceiptError('public_readback_evidence_required');
  }
  if (pub.publicMxVerified !== true || pub.ptrForwardConfirmed !== true || pub.tlsVerified !== true || pub.imapReadbackVerified !== true) {
    throw new LeaseReceiptError('public_readback_incomplete');
  }
  const ind = payload.independentAcceptance;
  if (!ind || typeof ind !== 'object') {
    throw new LeaseReceiptError('independent_acceptance_required');
  }
  const author = String(ind.author || '').trim().toLowerCase();
  const reviewer = String(ind.reviewer || '').trim().toLowerCase();
  if (!author || !reviewer || author === reviewer) {
    throw new LeaseReceiptError('independent_reviewer_must_differ_from_author');
  }
  if (!Number.isFinite(Date.parse(ind.approvedAt || ''))) {
    throw new LeaseReceiptError('independent_acceptance_timestamp_invalid');
  }
}

export function signCommissioningReceipt(evidence, {
  lease,
  privateKeyPem,
  publicKeyPem,
  keyCustody = 'ephemeral-local-verification-key',
  acceptanceBoundary = 'LOCAL_ISOLATED_PRIVATE_COMMISSIONING_ONLY',
  revokedLeaseIds = new Set(),
  usedNonces = null,
  now = Date.now(),
} = {}) {
  if (!evidence || typeof evidence !== 'object') {
    throw new LeaseReceiptError('receipt_evidence_required');
  }
  if (!ACCEPTANCE_BOUNDARIES.includes(acceptanceBoundary)) {
    throw new LeaseReceiptError('acceptance_boundary_invalid');
  }
  if (!privateKeyPem || !publicKeyPem) {
    throw new LeaseReceiptError('signing_keypair_required');
  }

  assertLeaseValid(lease, {
    expectedHeadCommit: evidence.expectedHeadCommit || lease?.expectedHeadCommit,
    revokedLeaseIds,
    usedNonces,
    consumeNonce: true,
    now,
  });

  const signedAt = new Date(typeof now === 'number' ? now : Date.parse(now)).toISOString();
  const payload = {
    schema: 'aift.mail.commissioning-receipt.v1',
    acceptanceBoundary,
    expectedHeadCommit: lease.expectedHeadCommit,
    lease: {
      leaseId: lease.leaseId,
      targetRepo: lease.targetRepo,
      headBranch: lease.headBranch,
      steward: lease.steward,
      scope: lease.scope,
      fencingToken: lease.fencingToken,
      ttlSeconds: lease.ttlSeconds,
      issuedAt: lease.issuedAt,
      expiresAt: lease.expiresAt,
      nonce: lease.nonce,
    },
    signedAt,
    evidence,
  };

  if (acceptanceBoundary === 'PUBLIC_PRODUCTION_READBACK_VERIFIED') {
    assertPublicProductionEvidence(evidence);
  }

  const canonical = canonicalJson(payload);
  const canonicalBytes = Buffer.from(canonical, 'utf8');
  const contentDigestHex = sha256Hex(canonicalBytes);
  const sigBuf = cryptoSign(null, canonicalBytes, privateKeyPem);
  const keyFingerprint = sha256Hex(publicKeyPem);

  return {
    payload,
    contentDigest: {
      algorithm: 'sha256',
      hex: contentDigestHex,
      isDigitalSignature: false,
    },
    digitalSignature: {
      algorithm: 'ed25519',
      signatureBase64: sigBuf.toString('base64'),
      publicKeyPem,
      keyFingerprint,
      keyCustody: String(keyCustody),
      signedAt,
      isDigitalSignature: true,
    },
  };
}

export function verifyCommissioningReceipt(receipt, {
  expectedHeadCommit = null,
  trustedPublicKeyPem = null,
  requirePublicProduction = false,
} = {}) {
  if (!receipt || typeof receipt !== 'object') {
    throw new LeaseReceiptError('receipt_invalid');
  }
  const { payload, contentDigest, digitalSignature } = receipt;
  if (!payload || payload.schema !== 'aift.mail.commissioning-receipt.v1') {
    throw new LeaseReceiptError('receipt_schema_invalid');
  }
  if (!ACCEPTANCE_BOUNDARIES.includes(payload.acceptanceBoundary)) {
    throw new LeaseReceiptError('acceptance_boundary_invalid');
  }
  if (requirePublicProduction && payload.acceptanceBoundary !== 'PUBLIC_PRODUCTION_READBACK_VERIFIED') {
    throw new LeaseReceiptError('public_production_acceptance_required');
  }
  if (payload.acceptanceBoundary === 'PUBLIC_PRODUCTION_READBACK_VERIFIED') {
    assertPublicProductionEvidence(payload.evidence || {});
  }
  if (expectedHeadCommit && payload.expectedHeadCommit !== expectedHeadCommit) {
    throw new LeaseReceiptError('receipt_commit_mismatch');
  }

  // Validate lease metadata & 600s cap at signing time.
  const lease = { schema: 'aift.monolithic0de.lease.v1', expectedHeadCommit: payload.expectedHeadCommit, ...payload.lease };
  assertLeaseValid(lease, { expectedHeadCommit: payload.expectedHeadCommit, now: payload.signedAt });

  // Verify SHA-256 content digest explicitly marked as non-signature.
  if (!contentDigest || contentDigest.algorithm !== 'sha256' || contentDigest.isDigitalSignature !== false) {
    throw new LeaseReceiptError('content_digest_invalid');
  }
  const canonicalBytes = Buffer.from(canonicalJson(payload), 'utf8');
  const recomputedDigest = sha256Hex(canonicalBytes);
  if (recomputedDigest !== contentDigest.hex) {
    throw new LeaseReceiptError('content_digest_mismatch');
  }

  // Verify real Ed25519 digital signature.
  if (!digitalSignature || digitalSignature.algorithm !== 'ed25519' || digitalSignature.isDigitalSignature !== true) {
    throw new LeaseReceiptError('digital_signature_metadata_invalid');
  }
  const verifyKey = trustedPublicKeyPem || digitalSignature.publicKeyPem;
  if (!verifyKey) throw new LeaseReceiptError('verification_public_key_missing');
  if (trustedPublicKeyPem && sha256Hex(trustedPublicKeyPem) !== digitalSignature.keyFingerprint) {
    throw new LeaseReceiptError('trusted_key_fingerprint_mismatch');
  }
  const sigBuf = Buffer.from(String(digitalSignature.signatureBase64 || ''), 'base64');
  const verified = cryptoVerify(null, canonicalBytes, verifyKey, sigBuf);
  if (!verified) {
    throw new LeaseReceiptError('digital_signature_verification_failed');
  }

  return {
    verified: true,
    acceptanceBoundary: payload.acceptanceBoundary,
    expectedHeadCommit: payload.expectedHeadCommit,
    leaseId: payload.lease.leaseId,
    fencingToken: payload.lease.fencingToken,
    keyFingerprint: digitalSignature.keyFingerprint,
    contentDigestSha256: recomputedDigest,
  };
}

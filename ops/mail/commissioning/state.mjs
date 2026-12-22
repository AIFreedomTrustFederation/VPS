// Machine-readable commissioning state machine for Federation Mail nodes.
// States are explicit; illegal jumps, unknown inputs, and direct unguarded
// transitions to COMMISSIONED fail closed.

import { assertLeaseValid, verifyCommissioningReceipt } from './lease-receipt.mjs';

const INTERNAL_COMMISSION_GATE = Symbol('aift.mail.internal-commission-gate');

export const STATES = Object.freeze([
  'DISCOVERED', 'INELIGIBLE', 'ELIGIBLE', 'AUTHORIZATION_REQUIRED', 'PROVISIONING',
  'CONFIGURED', 'DNS_PENDING', 'TRANSPORT_PENDING', 'ACCEPTANCE_PENDING', 'ACCEPTED',
  'COMMISSIONED', 'DEGRADED', 'RECOVERY_REQUIRED', 'REVOKED',
]);

export const TRANSITIONS = Object.freeze({
  DISCOVERED: ['INELIGIBLE', 'ELIGIBLE'],
  INELIGIBLE: ['ELIGIBLE', 'REVOKED'],
  ELIGIBLE: ['AUTHORIZATION_REQUIRED', 'PROVISIONING', 'INELIGIBLE'],
  AUTHORIZATION_REQUIRED: ['PROVISIONING', 'INELIGIBLE', 'REVOKED'],
  PROVISIONING: ['CONFIGURED', 'RECOVERY_REQUIRED', 'INELIGIBLE'],
  CONFIGURED: ['DNS_PENDING', 'TRANSPORT_PENDING', 'ACCEPTANCE_PENDING', 'RECOVERY_REQUIRED'],
  DNS_PENDING: ['TRANSPORT_PENDING', 'ACCEPTANCE_PENDING', 'RECOVERY_REQUIRED', 'REVOKED'],
  TRANSPORT_PENDING: ['ACCEPTANCE_PENDING', 'RECOVERY_REQUIRED', 'REVOKED'],
  ACCEPTANCE_PENDING: ['ACCEPTED', 'DEGRADED', 'RECOVERY_REQUIRED', 'REVOKED'],
  ACCEPTED: ['COMMISSIONED', 'DEGRADED', 'RECOVERY_REQUIRED', 'REVOKED'],
  COMMISSIONED: ['DEGRADED', 'RECOVERY_REQUIRED', 'REVOKED'],
  DEGRADED: ['RECOVERY_REQUIRED', 'ACCEPTED', 'COMMISSIONED'],
  RECOVERY_REQUIRED: ['CONFIGURED', 'ACCEPTANCE_PENDING', 'REVOKED'],
  REVOKED: [],
});

export const INITIAL_STATE = 'DISCOVERED';
export const TERMINAL_STATES = Object.freeze(['REVOKED']);

export class StateError extends Error {
  constructor(reason) { super(reason); this.name = 'StateError'; this.reason = reason; }
}

// Methods the durable authority store must expose for replay/revocation/fencing/clock checks.
export const DURABLE_AUTHORITY_STORE_METHODS = Object.freeze(['read', 'checkClock', 'isRevoked', 'isNonceUsed', 'lastFence', 'commitLeaseUse', 'revokeLease']);

export function isDurableAuthorityStore(store) {
  return Boolean(store) && typeof store === 'object'
    && DURABLE_AUTHORITY_STORE_METHODS.every((method) => typeof store[method] === 'function');
}

export function assertDurableAuthorityStore(store) {
  if (!isDurableAuthorityStore(store)) throw new StateError('durable_authority_store_required');
  return store;
}

export function isValidState(state) { return STATES.includes(state); }
export function canTransition(from, to) { return isValidState(from) && isValidState(to) && TRANSITIONS[from].includes(to); }

export function transition(from, to, event = 'UNKNOWN', extra = {}) {
  if (!isValidState(from)) throw new StateError(`unknown_state:${from}`);
  if (!canTransition(from, to)) throw new StateError(`illegal_transition:${from}->${to}`);
  if (to === 'COMMISSIONED' && extra?.gateToken !== INTERNAL_COMMISSION_GATE) {
    throw new StateError('direct_commissioning_bypass_forbidden');
  }
  return { from, to, event, at: extra.at || new Date().toISOString(), detail: extra.detail || null };
}

export function reduce(events, initial = INITIAL_STATE) {
  let state = initial;
  const log = [];
  for (const event of events) {
    if (!event || typeof event !== 'object') throw new StateError('invalid_event');
    const next = event.to;
    if (!canTransition(state, next)) throw new StateError(`illegal_transition:${state}->${next}`);
    if (next === 'COMMISSIONED') throw new StateError('direct_commissioning_bypass_forbidden');
    log.push({ ...event, from: state, at: event.at || new Date().toISOString() });
    state = next;
  }
  return { state, log };
}

export function assertCommissionedTransition(from, to, {
  event = 'COMMISSIONING_TRANSITION', lease, expectedHeadCommit,
  expectedTargetRepo = null, expectedResource = null, expectedScope = null, expectedPrincipal = null,
  receipt = null, trustedPublicKeyPem = null, pinnedReceiptPublicKeys = null,
  pinnedIssuerPublicKeys = null, pinnedReviewerPublicKeys = null,
  revokedLeaseIds = new Set(), durableStore = null, authorityAdapter = null, now = Date.now(),
} = {}) {
  if (!canTransition(from, to)) throw new StateError(`illegal_transition:${from}->${to}`);
  const isCommissioning = to === 'COMMISSIONED';
  if (isCommissioning) {
    // Replay, revocation, fencing, and clock-rollback state live only in the durable
    // authority store, so COMMISSIONED is impossible without a valid store (fail closed).
    assertDurableAuthorityStore(durableStore);
    if (!receipt) throw new StateError('signed_commissioning_receipt_required');
    if (!lease || !receipt?.payload?.lease || receipt.payload.lease.leaseId !== lease.leaseId || receipt.payload.lease.fencingToken !== lease.fencingToken || receipt.payload.lease.nonce !== lease.nonce) {
      throw new StateError('receipt_lease_mismatch');
    }
    verifyCommissioningReceipt(receipt, {
      expectedHeadCommit, expectedTargetRepo, expectedResource, expectedScope, expectedPrincipal,
      trustedPublicKeyPem, pinnedReceiptPublicKeys, pinnedIssuerPublicKeys, pinnedReviewerPublicKeys,
      requirePublicProduction: true, durableStore,
    });
  }
  assertLeaseValid(lease, {
    expectedHeadCommit, expectedTargetRepo, expectedResource, expectedScope, expectedPrincipal,
    pinnedIssuerPublicKeys, requireCanonicalIssuerSignature: isCommissioning, revokedLeaseIds, durableStore, consumeNonce: true, now,
  });
  if (authorityAdapter && typeof authorityAdapter.assertAuthorized === 'function') {
    authorityAdapter.assertAuthorized({ from, to, lease, expectedHeadCommit, receipt, now });
  }
  return transition(from, to, event, {
    gateToken: isCommissioning ? INTERNAL_COMMISSION_GATE : undefined,
    detail: { leaseId: lease.leaseId, fencingToken: lease.fencingToken, expectedHeadCommit: lease.expectedHeadCommit, receiptVerified: Boolean(receipt) },
  });
}

export function manifest() {
  return { schema: 'aift.mail.commissioning-state.v1', initial: INITIAL_STATE, states: STATES, transitions: TRANSITIONS, terminal: TERMINAL_STATES, guardedStates: ['COMMISSIONED'] };
}

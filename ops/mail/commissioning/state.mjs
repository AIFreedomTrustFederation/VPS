// Machine-readable commissioning state machine for Federation Mail nodes.
// States are explicit; illegal jumps and unknown inputs fail closed.
export const STATES = Object.freeze([
  'DISCOVERED',
  'INELIGIBLE',
  'ELIGIBLE',
  'AUTHORIZATION_REQUIRED',
  'PROVISIONING',
  'CONFIGURED',
  'DNS_PENDING',
  'TRANSPORT_PENDING',
  'ACCEPTANCE_PENDING',
  'ACCEPTED',
  'COMMISSIONED',
  'DEGRADED',
  'RECOVERY_REQUIRED',
  'REVOKED',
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
  constructor(reason) {
    super(reason);
    this.name = 'StateError';
    this.reason = reason;
  }
}

export function isValidState(state) {
  return STATES.includes(state);
}

export function canTransition(from, to) {
  return isValidState(from) && isValidState(to) && TRANSITIONS[from].includes(to);
}

export function transition(from, to, event = 'UNKNOWN', extra = {}) {
  if (!isValidState(from)) throw new StateError(`unknown_state:${from}`);
  if (!canTransition(from, to)) throw new StateError(`illegal_transition:${from}->${to}`);
  return {
    from,
    to,
    event,
    at: extra.at || new Date().toISOString(),
    detail: extra.detail || null,
  };
}

export function reduce(events, initial = INITIAL_STATE) {
  let state = initial;
  const log = [];
  for (const event of events) {
    if (!event || typeof event !== 'object') throw new StateError('invalid_event');
    const next = event.to;
    if (!canTransition(state, next)) throw new StateError(`illegal_transition:${state}->${next}`);
    log.push({ ...event, from: state, at: event.at || new Date().toISOString() });
    state = next;
  }
  return { state, log };
}

export function manifest() {
  return {
    schema: 'aift.mail.commissioning-state.v1',
    initial: INITIAL_STATE,
    states: STATES,
    transitions: TRANSITIONS,
    terminal: TERMINAL_STATES,
  };
}
import { assertLeaseValid, verifyCommissioningReceipt } from './lease-receipt.mjs';

export function assertCommissionedTransition(from, to, {
  event = 'COMMISSIONING_TRANSITION',
  lease,
  expectedHeadCommit,
  receipt = null,
  trustedPublicKeyPem = null,
  revokedLeaseIds = new Set(),
  now = Date.now(),
} = {}) {
  assertLeaseValid(lease, { expectedHeadCommit, revokedLeaseIds, now });
  if (to === 'COMMISSIONED') {
    if (!receipt) throw new StateError('signed_commissioning_receipt_required');
    verifyCommissioningReceipt(receipt, {
      expectedHeadCommit,
      trustedPublicKeyPem,
      requirePublicProduction: true,
    });
  }
  return transition(from, to, event, {
    detail: {
      leaseId: lease.leaseId,
      fencingToken: lease.fencingToken,
      expectedHeadCommit: lease.expectedHeadCommit,
      receiptVerified: Boolean(receipt),
    },
  });
}

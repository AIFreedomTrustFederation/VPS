import { test } from 'node:test';
import assert from 'node:assert/strict';
import { STATES, TRANSITIONS, canTransition, transition, reduce, manifest, StateError, INITIAL_STATE } from '../state.mjs';

test('declares every commissioning state and a terminal revocation', () => {
  for (const state of ['DISCOVERED', 'INELIGIBLE', 'ELIGIBLE', 'AUTHORIZATION_REQUIRED', 'PROVISIONING', 'CONFIGURED', 'DNS_PENDING', 'TRANSPORT_PENDING', 'ACCEPTANCE_PENDING', 'ACCEPTED', 'COMMISSIONED', 'DEGRADED', 'RECOVERY_REQUIRED', 'REVOKED']) assert.ok(STATES.includes(state));
  assert.deepEqual(manifest().terminal, ['REVOKED']);
  assert.deepEqual(manifest().guardedStates, ['COMMISSIONED']);
  assert.equal(INITIAL_STATE, 'DISCOVERED');
});

test('rejects illegal jumps, unknown states, and direct commissioning bypass', () => {
  assert.equal(canTransition('DISCOVERED', 'COMMISSIONED'), false);
  assert.throws(() => transition('DISCOVERED', 'COMMISSIONED', 'jump'), StateError);
  assert.throws(() => transition('ACCEPTED', 'COMMISSIONED', 'bypass'), /direct_commissioning_bypass_forbidden/);
  assert.throws(() => reduce([{ to: 'COMMISSIONED', event: 'bypass' }], 'ACCEPTED'), /direct_commissioning_bypass_forbidden/);
  assert.throws(() => transition('BOGUS', 'ELIGIBLE'), StateError);
  assert.throws(() => transition('DISCOVERED', 'BOGUS'), StateError);
});

test('follows the pre-commissioning path up to ACCEPTED and records every event', () => {
  const events = [
    { to: 'ELIGIBLE', event: 'discover_eligible' }, { to: 'AUTHORIZATION_REQUIRED', event: 'authorization_required' },
    { to: 'PROVISIONING', event: 'authorization_granted' }, { to: 'CONFIGURED', event: 'configured' },
    { to: 'DNS_PENDING', event: 'dns_pending' }, { to: 'TRANSPORT_PENDING', event: 'dns_verified' },
    { to: 'ACCEPTANCE_PENDING', event: 'transport_verified' }, { to: 'ACCEPTED', event: 'accepted' },
  ];
  const result = reduce(events);
  assert.equal(result.state, 'ACCEPTED');
  assert.equal(result.log.length, events.length);
  assert.equal(result.log[0].from, 'DISCOVERED');
  assert.equal(result.log.at(-1).to, 'ACCEPTED');
});

test('supports degradation and recovery without bypassing the machine', () => {
  assert.equal(canTransition('COMMISSIONED', 'DEGRADED'), true);
  assert.equal(canTransition('DEGRADED', 'RECOVERY_REQUIRED'), true);
  assert.equal(canTransition('RECOVERY_REQUIRED', 'CONFIGURED'), true);
  assert.throws(() => transition('COMMISSIONED', 'ACCEPTED'), StateError);
});

test('revocation is terminal', () => {
  assert.deepEqual(TRANSITIONS.REVOKED, []);
  assert.throws(() => transition('REVOKED', 'DISCOVERED', 'undo'), StateError);
  const result = reduce([{ to: 'REVOKED', event: 'revoke' }], 'ACCEPTED');
  assert.equal(result.state, 'REVOKED');
});

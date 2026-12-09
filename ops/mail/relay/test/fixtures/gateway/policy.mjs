// Test-only stub for the two names the vendored gateway email.mjs imports from
// its ./policy.mjs. The real module lives in www.aifreedomtrust.com; only
// PolicyError and randomToken are needed for FetchEmailSender to load.
import { randomBytes } from 'node:crypto';

export class PolicyError extends Error {
  constructor(status, code, message) {
    super(message);
    this.name = 'PolicyError';
    this.status = status;
    this.code = code;
  }
}

export function randomToken(bytes = 32) {
  return randomBytes(bytes).toString('base64url');
}

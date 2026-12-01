// Pure request-authorization policy for the dashboard API.
// Kept free of Next.js imports so tests can load it directly with Node's type stripping.
import { createHash, createHmac, randomBytes, timingSafeEqual } from 'node:crypto';

export const SESSION_COOKIE = 'aift_dashboard_session';
export const SESSION_MAX_AGE_SECONDS = 12 * 60 * 60;
const SESSION_CONTEXT = 'aift-dashboard-session-v2';
const MUTATING_METHODS = new Set(['POST', 'PUT', 'PATCH', 'DELETE']);

// Mutating routes that skip the dashboard-token gate. Keep this list short:
// every entry must authenticate on its own or be harmless.
export const PUBLIC_MUTATING_API_ROUTES: ReadonlyArray<{ method: string; path: string; reason: string }> = [
  { method: 'POST', path: '/api/nodes/heartbeat', reason: 'Node agents authenticate with AIFT_NODE_TOKEN inside the handler.' },
  { method: 'POST', path: '/api/session', reason: 'Sign-in: the handler verifies the dashboard token before setting a session cookie.' },
  { method: 'DELETE', path: '/api/session', reason: 'Sign-out only clears the session cookie.' },
];

export type ApiAuthInput = {
  method: string;
  pathname: string;
  authorization?: string | null;
  sessionCookie?: string | null;
  origin?: string | null;
  host?: string | null;
  forwardedHost?: string | null;
};

export type ApiAuthDecision =
  | { ok: true; via: 'safe-method' | 'public-route' | 'bearer' | 'session' }
  | { ok: false; status: 401 | 403 | 503; error: string };

/** Constant-time string comparison. Hashing first equalizes lengths so timingSafeEqual never throws. */
export function safeEqual(provided: string, expected: string): boolean {
  const a = createHash('sha256').update(provided, 'utf8').digest();
  const b = createHash('sha256').update(expected, 'utf8').digest();
  return timingSafeEqual(a, b);
}

/** Each login gets a random nonce and a signed expiration enforced by the server. */
export function sessionValueForToken(token: string, now = Math.floor(Date.now() / 1000)): string {
  const payload = `${now + SESSION_MAX_AGE_SECONDS}.${randomBytes(32).toString('hex')}`;
  const mac = createHmac('sha256', token).update(`${SESSION_CONTEXT}.${payload}`).digest('hex');
  return `${payload}.${mac}`;
}

export function validSessionValue(cookie: string, token: string, now = Math.floor(Date.now() / 1000)): boolean {
  if (!token) return false;
  const match = /^(\d{1,12})\.([a-f0-9]{64})\.([a-f0-9]{64})$/.exec(cookie);
  if (!match) return false;
  const [, expiry, nonce, mac] = match;
  const expires = Number(expiry);
  if (!Number.isSafeInteger(expires) || expires <= now || expires > now + SESSION_MAX_AGE_SECONDS) return false;
  const expected = createHmac('sha256', token).update(`${SESSION_CONTEXT}.${expiry}.${nonce}`).digest('hex');
  return safeEqual(mac, expected);
}

export function isMutatingMethod(method: string): boolean {
  return MUTATING_METHODS.has(method.toUpperCase());
}

function normalizePath(pathname: string): string {
  const trimmed = pathname.replace(/\/+$/, '');
  return trimmed || '/';
}

export function isPublicMutatingRoute(method: string, pathname: string): boolean {
  const m = method.toUpperCase();
  const p = normalizePath(pathname);
  return PUBLIC_MUTATING_API_ROUTES.some((route) => route.method === m && route.path === p);
}

function hostOf(value: string): string | null {
  try {
    return new URL(value).host.toLowerCase();
  } catch {
    return null;
  }
}

function isSameOrigin(input: ApiAuthInput): boolean {
  // Browsers send Origin on cross-site POSTs; its absence means a same-origin
  // navigation from an older browser or a non-browser client. The session cookie
  // is SameSite=Strict, so cross-site requests do not carry it anyway.
  if (!input.origin) return true;
  const originHost = hostOf(input.origin);
  if (!originHost) return false;
  const candidates = [input.host, input.forwardedHost]
    .filter((value): value is string => Boolean(value))
    .flatMap((value) => value.split(',').map((part) => part.trim().toLowerCase()));
  return candidates.includes(originHost);
}

/** Checks the bearer token or session cookie against the configured dashboard token. */
export function checkDashboardCredentials(input: ApiAuthInput, dashboardToken: string): ApiAuthDecision {
  if (!dashboardToken) {
    return { ok: false, status: 503, error: 'AIFT_DASHBOARD_TOKEN is not configured, so dashboard actions are disabled. Set it on the server and restart the dashboard.' };
  }

  const header = (input.authorization || '').trim();
  const bearer = /^Bearer\s+(.+)$/i.exec(header);
  if (bearer) {
    return safeEqual(bearer[1].trim(), dashboardToken)
      ? { ok: true, via: 'bearer' }
      : { ok: false, status: 401, error: 'Unauthorized.' };
  }

  if (input.sessionCookie) {
    if (!validSessionValue(input.sessionCookie, dashboardToken)) {
      return { ok: false, status: 401, error: 'Your dashboard session is no longer valid. Sign in again at /login.' };
    }
    if (!isSameOrigin(input)) {
      return { ok: false, status: 403, error: 'Cross-origin dashboard request rejected.' };
    }
    return { ok: true, via: 'session' };
  }

  return { ok: false, status: 401, error: 'Sign in at /login, or send Authorization: Bearer <AIFT_DASHBOARD_TOKEN>.' };
}

/** Private reads containing conversations, terminal output or local file metadata. */
export function isProtectedRead(input: ApiAuthInput): boolean {
  const method = input.method.toUpperCase();
  if (method !== 'GET' && method !== 'HEAD') return false;
  const path = normalizePath(input.pathname);
  return path === '/api/local-action-logs' ||
    path === '/api/webai/conversations' ||
    path === '/api/webai/context';
}

/** Policy applied to every /api request. Private reads and non-exempt writes require credentials. */
export function authorizeApiRequest(input: ApiAuthInput, dashboardToken: string): ApiAuthDecision {
  if (isProtectedRead(input)) return checkDashboardCredentials(input, dashboardToken);
  if (!isMutatingMethod(input.method)) return { ok: true, via: 'safe-method' };
  if (isPublicMutatingRoute(input.method, input.pathname)) return { ok: true, via: 'public-route' };
  return checkDashboardCredentials(input, dashboardToken);
}

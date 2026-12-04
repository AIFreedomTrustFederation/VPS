import { NextRequest, NextResponse } from 'next/server';
import { authorizeApiRequest, isProtectedRead, SESSION_COOKIE } from './lib/api-auth-policy';

// Protected reads and mutating /api requests need the dashboard token (Authorization: Bearer)
// or the session cookie set by /login. See PUBLIC_MUTATING_API_ROUTES for the
// few routes that authenticate themselves.
export function proxy(request: NextRequest) {
  const input = {
      method: request.method,
      pathname: request.nextUrl.pathname,
      authorization: request.headers.get('authorization'),
      sessionCookie: request.cookies.get(SESSION_COOKIE)?.value ?? null,
      origin: request.headers.get('origin'),
      host: request.headers.get('host'),
      forwardedHost: request.headers.get('x-forwarded-host'),
  };
  const decision = authorizeApiRequest(input, process.env.AIFT_DASHBOARD_TOKEN || '');

  const response = decision.ok
    ? NextResponse.next()
    : NextResponse.json({ ok: false, error: decision.error }, { status: decision.status });
  if (isProtectedRead(input)) response.headers.set('Cache-Control', 'private, no-store');
  return response;
}

export const config = {
  matcher: ['/api/:path*'],
};

import { NextRequest, NextResponse } from 'next/server';
import { config } from '@/lib/config';
import { cloudStatus } from '@/lib/cloud-status';
import { CLOUD_SESSION_COOKIE, CLOUD_SESSION_MAX_AGE_SECONDS, issueCloudSession, revokeCloudSession } from '@/lib/cloud-session-store';
import { safeEqual, sessionValueForToken, SESSION_COOKIE, SESSION_MAX_AGE_SECONDS } from '@/lib/api-auth-policy';

function isHttps(request: NextRequest) {
  const forwarded = (request.headers.get('x-forwarded-proto') || '').split(',')[0].trim().toLowerCase();
  return forwarded === 'https' || request.nextUrl.protocol === 'https:';
}

function cloudSessionGuard(request: NextRequest) {
  if (process.env.AIFT_CLOUD_OPERATOR_PREVIEW !== 'true') return null;
  if (cloudStatus(process.env).status !== 200) {
    return NextResponse.json({ ok: false, error: 'Cloud preview unavailable.' }, { status: 503 });
  }
  if (request.headers.get('origin') !== 'https://vps.aifreedomtrust.com' || !isHttps(request)) {
    return NextResponse.json({ ok: false, error: 'Cross-origin or insecure sign-in rejected.' }, { status: 403 });
  }
  return null;
}

// Sign in: exchange the dashboard token for an HttpOnly, SameSite=Strict session cookie.
export async function POST(request: NextRequest) {
  const denied = cloudSessionGuard(request);
  if (denied) return denied;
  if (process.env.AIFT_CLOUD_OPERATOR_PREVIEW === 'true' && request.headers.get('content-type')?.split(';')[0].trim().toLowerCase() !== 'application/json') {
    return NextResponse.json({ ok: false, error: 'Expected JSON.' }, { status: 415 });
  }
  if (!config.dashboardToken) {
    return NextResponse.json({ ok: false, error: 'AIFT_DASHBOARD_TOKEN is not configured on this node.' }, { status: 503 });
  }

  const body = await request.json().catch(() => ({}));
  const token = typeof body.token === 'string' ? body.token.trim() : '';

  if (!token || !safeEqual(token, config.dashboardToken)) {
    return NextResponse.json({ ok: false, error: 'That token is not correct.' }, { status: 401 });
  }

  const preview = process.env.AIFT_CLOUD_OPERATOR_PREVIEW === 'true';
  let value: string;
  try {
    value = preview
      ? issueCloudSession(process.env.AIFT_CLOUD_SESSION_DB || '', config.dashboardToken, request.cookies.get(CLOUD_SESSION_COOKIE)?.value || '')
      : sessionValueForToken(config.dashboardToken);
  } catch {
    return NextResponse.json({ ok: false, error: 'Cloud session unavailable.' }, { status: 503 });
  }
  const response = NextResponse.json({ ok: true });
  response.cookies.set({
    name: preview ? CLOUD_SESSION_COOKIE : SESSION_COOKIE,
    value,
    httpOnly: true,
    sameSite: 'strict',
    secure: isHttps(request),
    path: '/',
    maxAge: preview ? CLOUD_SESSION_MAX_AGE_SECONDS : SESSION_MAX_AGE_SECONDS,
  });
  return response;
}

// Sign out.
export async function DELETE(request: NextRequest) {
  const denied = cloudSessionGuard(request);
  if (denied) return denied;
  const preview = process.env.AIFT_CLOUD_OPERATOR_PREVIEW === 'true';
  if (preview) {
    try {
      revokeCloudSession(process.env.AIFT_CLOUD_SESSION_DB || '', config.dashboardToken, request.cookies.get(CLOUD_SESSION_COOKIE)?.value || '');
    } catch {
      return NextResponse.json({ ok: false, error: 'Cloud session revocation unavailable.' }, { status: 503 });
    }
  }
  const response = NextResponse.json({ ok: true });
  response.cookies.set({ name: preview ? CLOUD_SESSION_COOKIE : SESSION_COOKIE, value: '', httpOnly: true, sameSite: 'strict', secure: isHttps(request), path: '/', maxAge: 0 });
  return response;
}

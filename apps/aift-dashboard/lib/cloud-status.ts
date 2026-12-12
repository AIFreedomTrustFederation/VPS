// Minimal configuration marker, not a health, deployment or security assertion.
export function cloudStatus(env: Record<string, string | undefined>) {
  const configured = env.AIFT_CLOUD_OPERATOR_PREVIEW === 'true'
    && Boolean(env.AIFT_DASHBOARD_TOKEN?.trim())
    && Boolean(env.AIFT_CLOUD_SESSION_DB?.startsWith('/'))
    && (env.AIFT_ENABLE_LOCAL_EXEC_ROUTES === undefined || env.AIFT_ENABLE_LOCAL_EXEC_ROUTES === '');
  return {
    status: configured ? 200 : 503,
    body: { service: 'aift-cloud', protocol: 1, mode: 'operator-preview',
      state: configured ? 'configured' : 'unavailable' }
  };
}

// Independent of the edge allowlist. In preview mode the local origin must
// not serve normal dashboard pages or workload APIs, even with a valid token.
// The existing deployment health probe is deliberately retained on loopback;
// it is never allowed through the public operator gateway.
export function cloudPreviewRouteAllowed(method: string, pathname: string): boolean {
  const verb = method.toUpperCase();
  const read = verb === 'GET' || verb === 'HEAD';
  if (pathname === '/cloud/federation') return read || verb === 'POST';
  if (pathname === '/cloud/federation/callback') return read;
  if (pathname === '/api/session') return verb === 'POST' || verb === 'DELETE';
  if (!read) return false;
  if (['/api/cloud-status', '/api/health', '/cloud', '/login', '/manifest.webmanifest'].includes(pathname)) return true;
  // Reject encoded, traversal, or ambiguous paths; do not normalize into an allow.
  const parts = pathname.slice(1).split('/');
  if (!pathname.startsWith('/') || /[\\%]/.test(pathname) || parts.some(part => !part || part === '.' || part === '..')) return false;
  return pathname.startsWith('/_next/static/') || pathname.startsWith('/icons/');
}

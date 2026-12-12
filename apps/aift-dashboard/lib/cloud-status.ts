// Minimal configuration marker, not a health, deployment or security assertion.
export function cloudStatus(env: Record<string, string | undefined>) {
  const configured = env.AIFT_CLOUD_OPERATOR_PREVIEW === 'true'
    && Boolean(env.AIFT_DASHBOARD_TOKEN?.trim())
    && (env.AIFT_ENABLE_LOCAL_EXEC_ROUTES === undefined || env.AIFT_ENABLE_LOCAL_EXEC_ROUTES === '');
  return {
    status: configured ? 200 : 503,
    body: { service: 'aift-cloud', protocol: 1, mode: 'operator-preview',
      state: configured ? 'configured' : 'unavailable' }
  };
}

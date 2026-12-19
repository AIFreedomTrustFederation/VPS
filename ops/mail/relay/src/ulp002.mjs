// Stdlib-only ULP-002 lease client for the Mail relay (Node >= 22 global fetch).
//
// This is a client, not an authority. It refreshes an OAuth access token, calls
// the Monolithic0de MCP surface, and wraps a send in a 600s lease session that
// renews server-side after 300s and is released on exit. No token is logged.

import { readFileSync, writeFileSync, renameSync, unlinkSync } from 'node:fs';
import { dirname } from 'node:path';

class UlpError extends Error {
  constructor(message, status = null, detail = null) {
    super(message);
    this.name = 'UlpError';
    this.status = status;
    this.detail = detail;
  }
}

function readToken(file) {
  const raw = readFileSync(file, 'utf8');
  const data = JSON.parse(raw);
  if (!data.refresh_token && !data.access_token) throw new UlpError('token file has no refresh_token or access_token');
  return data;
}

function writeToken(file, data) {
  const tmp = `${file}.tmp`;
  writeFileSync(tmp, JSON.stringify(data, null, 2) + '\n', { mode: 0o600 });
  renameSync(tmp, file);
}

export function createUlpClient({ baseUrl, clientId, tokenFile, fetchImpl = globalThis.fetch }) {
  if (!baseUrl) throw new UlpError('ULP002_BASE_URL is required');
  if (!tokenFile) throw new UlpError('ULP002_TOKEN_FILE is required');
  const base = baseUrl.replace(/\/+$/, '');
  let cachedToken = null;
  let expiresAt = 0;

  function load() {
    if (cachedToken) return cachedToken;
    const data = readToken(tokenFile);
    cachedToken = data;
    expiresAt = Number(data.expires_at || 0);
    return cachedToken;
  }

  async function save(next) {
    cachedToken = next;
    expiresAt = Date.now() / 1000 + Number(next.expires_in || 300);
    try {
      writeToken(tokenFile, {
        client_id: next.client_id || clientId,
        refresh_token: next.refresh_token,
        access_token: next.access_token,
        expires_at: expiresAt,
      });
    } catch {
      // A read-only token file must not fail an otherwise valid refresh; the
      // in-memory token still works until expiry. The relay should provision
      // a writable 0600 token file in production.
    }
  }

  async function refresh() {
    const current = load();
    const body = new URLSearchParams({
      grant_type: 'refresh_token',
      refresh_token: current.refresh_token,
      client_id: clientId || current.client_id || '',
    });
    const res = await fetchImpl(`${base}/oauth/token`, {
      method: 'POST',
      headers: { 'content-type': 'application/x-www-form-urlencoded', accept: 'application/json' },
      body,
    });
    const text = await res.text();
    let parsed;
    try { parsed = JSON.parse(text); } catch { parsed = { raw: text }; }
    if (!res.ok || !parsed.access_token) throw new UlpError(`token refresh failed: ${res.status} ${text.slice(0, 500)}`, res.status, parsed);
    await save(parsed);
    return parsed.access_token;
  }

  async function accessToken() {
    if (cachedToken && expiresAt > Date.now() / 1000 + 30) return cachedToken.access_token;
    if (!cachedToken) load();
    if (!cachedToken.refresh_token) throw new UlpError('no refresh token and no usable access token');
    return refresh();
  }

  async function call(name, args = {}) {
    let bearer = await accessToken();
    const payload = { jsonrpc: '2.0', id: crypto.randomUUID(), method: 'tools/call', params: { name, arguments: args } };
    const send = async (auth) => {
      const res = await fetchImpl(`${base}/mcp`, {
        method: 'POST',
        headers: {
          'content-type': 'application/json',
          accept: 'application/json, text/event-stream',
          authorization: `Bearer ${auth}`,
        },
        body: JSON.stringify(payload),
      });
      const text = await res.text();
      let parsed;
      try { parsed = JSON.parse(text); } catch { parsed = { raw: text }; }
      return { res, parsed, text };
    };
    let out = await send(bearer);
    if (out.res.status === 401) {
      await refresh();
      bearer = accessToken();
      out = await send(bearer);
    }
    if (out.res.status !== 200) throw new UlpError(`MCP ${name} failed: ${out.res.status} ${out.text.slice(0, 500)}`, out.res.status, out.parsed);
    if (out.parsed.error) throw new UlpError(`MCP ${name} error: ${JSON.stringify(out.parsed.error)}`, out.res.status, out.parsed);
    const result = out.parsed.result || {};
    if (result.isError) throw new UlpError(`tool ${name} failed`, 200, result.structuredContent);
    return result.structuredContent || {};
  }

  return {
    async beginLease(scope, revision, operations) {
      const result = await call('ulp_lease_session_begin', {
        scope,
        revision,
        operations: [...new Set(operations)],
        executing: true,
      });
      if (!result.lease || !result.session) throw new UlpError('lease session begin returned no lease/session');
      return { lease: result.lease, session: result.session };
    },
    async endLease(sessionId, reason = 'work_complete') {
      return call('ulp_lease_session_end', { sessionId, reason });
    },
    async leaseSessionStatus(sessionId) {
      return call('ulp_lease_session_status', { sessionId });
    },
  };
}

export async function withLease(client, scope, revision, operations, fn) {
  const lease = await client.beginLease(scope, revision, operations);
  try {
    return await fn(lease);
  } finally {
    try {
      await client.endLease(lease.session.id, 'work_complete');
    } catch (err) {
      // The lease remains valid for at most its 600s window and then expires
      // fail-closed. Record the release failure for the caller/log; do not
      // claim a clean release.
      lease.releaseError = err;
    }
  }
}
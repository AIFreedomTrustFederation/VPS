import test from 'node:test';
import assert from 'node:assert/strict';
import { chmodSync, mkdtempSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { createServer } from 'node:http';

import { createUlpClient, withLease } from '../src/ulp002.mjs';

function startMock({ deny = false } = {}) {
  const events = [];
  let accessToken = 'fake-access-token';
  let lease = null;
  let session = null;

  const server = createServer((req, res) => {
    let body = '';
    req.on('data', (chunk) => { body += chunk; });
    req.on('end', async () => {
      const send = (status, payload) => {
        const json = JSON.stringify(payload);
        res.writeHead(status, { 'content-type': 'application/json', 'content-length': Buffer.byteLength(json) });
        res.end(json);
      };
      if (req.url === '/oauth/token') {
        const form = Object.fromEntries(new URLSearchParams(body));
        if (form.grant_type !== 'refresh_token' || form.refresh_token !== 'fake-refresh-token') {
          return send(400, { error: 'invalid_grant' });
        }
        events.push({ event: 'refresh' });
        return send(200, {
          access_token: accessToken,
          refresh_token: 'fake-refresh-token',
          expires_in: 300,
          token_type: 'Bearer',
        });
      }
      if (req.url !== '/mcp') return send(404, { error: 'not found' });
      if (req.headers.authorization !== `Bearer ${accessToken}`) return send(401, { error: 'unauthorized' });
      let msg;
      try { msg = JSON.parse(body); } catch { return send(400, { error: 'bad json' }); }
      if (msg.method !== 'tools/call') return send(200, { jsonrpc: '2.0', id: msg.id, result: {} });
      const name = msg.params?.name;
      const args = msg.params?.arguments || {};
      if (name === 'ulp_lease_session_begin') {
        if (deny) {
          return send(200, {
            jsonrpc: '2.0',
            id: msg.id,
            result: { isError: true, structuredContent: { error: { code: 'lease_denied' } } },
          });
        }
        lease = {
          id: 'lease-mail-1',
          fencing: 1,
          scope: args.scope,
          revision: args.revision,
          operations: args.operations,
          state: 'active',
        };
        session = { id: 'session-mail-1', state: 'active', leaseId: lease.id };
        events.push({ event: 'begin', lease, session });
        return send(200, {
          jsonrpc: '2.0',
          id: msg.id,
          result: { structuredContent: { lease, session } },
        });
      }
      if (name === 'ulp_lease_session_end') {
        session = { ...(session || {}), state: 'ended' };
        lease = { ...(lease || {}), state: 'released' };
        events.push({ event: 'end', args });
        return send(200, {
          jsonrpc: '2.0',
          id: msg.id,
          result: { structuredContent: { session, lease } },
        });
      }
      if (name === 'ulp_lease_session_status') {
        return send(200, { jsonrpc: '2.0', id: msg.id, result: { structuredContent: { session, lease } } });
      }
      return send(200, { jsonrpc: '2.0', id: msg.id, result: { isError: true, structuredContent: { error: `unknown ${name}` } } });
    });
  });

  return new Promise((resolve) => {
    server.listen(0, '127.0.0.1', () => {
      resolve({
        baseUrl: `http://127.0.0.1:${server.address().port}`,
        events,
        get lease() { return lease; },
        get session() { return session; },
        close: () => new Promise((r) => server.close(r)),
      });
    });
  });
}

function tokenFile() {
  const dir = mkdtempSync(join(tmpdir(), 'aift-mail-ulp-'));
  const path = join(dir, 'token.json');
  writeFileSync(path, JSON.stringify({
    client_id: 'mail-client',
    refresh_token: 'fake-refresh-token',
    access_token: '',
    expires_at: 0,
  }));
  chmodSync(path, 0o600);
  return path;
}

test('mail relay lease session is acquired and released around the send', async () => {
  const mock = await startMock();
  try {
    const client = createUlpClient({ baseUrl: mock.baseUrl, clientId: 'mail-client', tokenFile: tokenFile() });
    const result = await withLease(client, 'mail:send', 'req-1', ['send'], async (lease) => {
      assert.equal(lease.lease.scope, 'mail:send');
      assert.equal(lease.lease.revision, 'req-1');
      assert.deepEqual(lease.lease.operations, ['send']);
      return 'sent';
    });
    assert.equal(result, 'sent');
    assert.deepEqual(mock.events.map((e) => e.event), ['refresh', 'begin', 'end']);
    assert.equal(mock.lease.state, 'released');
    assert.equal(mock.session.state, 'ended');
  } finally {
    await mock.close();
  }
});

test('mail relay fails closed when the lease is denied', async () => {
  const mock = await startMock({ deny: true });
  try {
    const client = createUlpClient({ baseUrl: mock.baseUrl, clientId: 'mail-client', tokenFile: tokenFile() });
    let called = false;
    await assert.rejects(
      withLease(client, 'mail:send', 'req-2', ['send'], async () => { called = true; }),
      /lease|tool/i,
    );
    assert.equal(called, false);
    assert.deepEqual(mock.events.map((e) => e.event), ['refresh']);
  } finally {
    await mock.close();
  }
});
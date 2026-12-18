import { test } from 'node:test';
import assert from 'node:assert/strict';
import { buildManifest, validateManifest, planManifest, applyManifest, createAdapter, toCloudflareRecordPayload, verifyMtaStsHttpsPolicy } from '../manifest.mjs';

const config = {
  domain: 'mail.aifreedomtrust.com', mailHost: 'mail.aifreedomtrust.com', mxHost: 'mail.aifreedomtrust.com', ipv4: '203.0.113.10',
  spf: 'v=spf1 ip4:203.0.113.10 -all', dkim: 'v=DKIM1; k=rsa; p=MIIBIjANBgkqhkiG9w0BAQEFAAOCAQ8A==',
  dmarc: 'v=DMARC1; p=quarantine; rua=mailto:dmarc@aifreedomtrust.com',
  mtaSts: 'https://mta-sts.mail.aifreedomtrust.com/.well-known/mta-sts.txt', tlsRpt: 'mailto:smtp-report@aifreedomtrust.com',
};

test('builds and validates a provider-neutral mail manifest with RFC-compliant owner names', () => {
  const manifest = buildManifest(config, '2026-12-17T00:00:00Z');
  assert.equal(manifest.schema, 'aift.mail.dns.v1');
  assert.equal(manifest.records.find((r) => /^v=DMARC1/i.test(r.value))?.name, '_dmarc.mail.aifreedomtrust.com');
  assert.equal(manifest.records.find((r) => r.name === '_mta-sts.mail.aifreedomtrust.com')?.value, 'v=STSv1; id=20261217000000');
  assert.equal(manifest.records.find((r) => r.name === '_smtp._tls.mail.aifreedomtrust.com')?.value, 'v=TLSRPTv1; rua=mailto:smtp-report@aifreedomtrust.com');
  assert.equal(manifest.records.find((r) => r.type === 'A')?.proxied, false);
  assert.equal(validateManifest(manifest), true);
});

test('paginates Cloudflare discovery across multiple pages, updates changed MX priority & proxied A, and verifies readback', async () => {
  const manifest = buildManifest(config, '2026-12-17T00:00:00Z');
  let idCounter = 100;
  const store = [
    { id: 'rec-a', name: 'mail.aifreedomtrust.com', type: 'A', content: '203.0.113.10', proxied: true, ttl: 300 },
    { id: 'rec-mx', name: 'mail.aifreedomtrust.com', type: 'MX', content: 'mail.aifreedomtrust.com', priority: 20, ttl: 300 },
    { id: 'rec-spf', name: 'mail.aifreedomtrust.com', type: 'TXT', content: config.spf, ttl: 300 },
  ];
  const calls = [];
  const fetchImpl = async (url, init = {}) => {
    const method = init.method || 'GET'; calls.push({ method, url });
    if (method === 'GET') {
      const page = Number(new URL(url).searchParams.get('page') || '1');
      const totalPages = Math.max(1, Math.ceil(store.length / 2));
      return { json: async () => ({ success: true, result: store.slice((page - 1) * 2, page * 2), result_info: { page, total_pages: totalPages } }) };
    }
    if (method === 'POST') { const created = { id: `cf-${idCounter++}`, ...JSON.parse(init.body) }; store.push(created); return { json: async () => ({ success: true, result: created }) }; }
    if (method === 'PUT') { const id = url.split('/').pop(); const idx = store.findIndex((r) => r.id === id); store[idx] = { ...store[idx], ...JSON.parse(init.body), id }; return { json: async () => ({ success: true, result: store[idx] }) }; }
    if (method === 'DELETE') { const id = url.split('/').pop(); const idx = store.findIndex((r) => r.id === id); if (idx !== -1) store.splice(idx, 1); return { json: async () => ({ success: true, result: { id } }) }; }
    throw new Error('unexpected method');
  };
  const adapter = createAdapter('cloudflare', { token: 'cf-test', zone: 'zone-1', fetchImpl });
  const dry = await applyManifest(manifest, adapter, { dryRun: true });
  assert.equal(dry.dryRun, true);
  assert.equal(calls.filter((c) => c.method !== 'GET').length, 0);
  const res = await applyManifest(manifest, adapter);
  assert.equal(res.readback.verified, true);
  assert.equal(store.find((r) => r.id === 'rec-a').proxied, false);
  assert.equal(store.find((r) => r.id === 'rec-mx').priority, 10);
  assert.ok(calls.some((c) => c.url.includes('page=2')));
});

test('detects singleton SPF/DMARC conflicts under ownership-aware planning and never creates duplicates', () => {
  const manifest = buildManifest(config, '2026-12-17T00:00:00Z');
  const existing = [
    { id: 'ext-spf', name: 'mail.aifreedomtrust.com', type: 'TXT', content: 'v=spf1 include:_spf.mx.cloudflare.net ~all' },
    { id: 'ext-dmarc', name: '_dmarc.mail.aifreedomtrust.com', type: 'TXT', content: 'v=DMARC1; p=none;' },
    { id: 'bad-dmarc', name: 'mail.aifreedomtrust.com', type: 'TXT', content: 'v=DMARC1; p=none;' },
  ];
  const plan = planManifest(manifest, existing, { ownedRecordIds: new Set(), allowUpdateOwnedOnly: true });
  assert.equal(plan.ok, false);
  const reasons = plan.conflicts.map((c) => c.reason);
  assert.ok(reasons.includes('unowned_singleton_spf_conflict'));
  assert.ok(reasons.includes('unowned_singleton_dmarc_conflict'));
  assert.ok(reasons.includes('misplaced_dmarc_on_bare_domain'));
});

test('rolls back partial apply failures restoring exact prior zone state', async () => {
  const manifest = buildManifest(config, '2026-12-17T00:00:00Z');
  const adapter = createAdapter('memory', {
    records: [{ id: 'rec-a', name: 'mail.aifreedomtrust.com', type: 'A', value: '203.0.113.10', proxied: true }],
    failOnCreate: (payload) => payload.name === '_dmarc.mail.aifreedomtrust.com',
  });
  await assert.rejects(() => applyManifest(manifest, adapter), /dns_apply_failed_rolled_back/);
  const after = await adapter.read();
  assert.equal(after.length, 1);
  assert.equal(after[0].proxied, true);
});

test('verifies actual RFC 8461 MTA-STS HTTPS policy and rejects invalid/mismatched policies', async () => {
  const manifest = buildManifest(config, '2026-12-17T00:00:00Z');
  const ok = await verifyMtaStsHttpsPolicy(manifest, {
    fetchImpl: async () => ({ ok: true, status: 200, headers: new Map([['content-type', 'text/plain; charset=utf-8']]), text: async () => 'version: STSv1\nmode: enforce\nmx: mail.aifreedomtrust.com\nmax_age: 604800\n' }),
  });
  assert.equal(ok.verified, true);
  await assert.rejects(() => verifyMtaStsHttpsPolicy(manifest, {
    fetchImpl: async () => ({ ok: true, status: 200, headers: new Map([['content-type', 'text/plain']]), text: async () => 'version: STSv1\nmode: enforce\nmx: other.example.com\nmax_age: 604800\n' }),
  }), /mta_sts_mx_mismatch/);
  await assert.rejects(() => verifyMtaStsHttpsPolicy(manifest, {
    fetchImpl: async () => ({ ok: true, status: 200, headers: new Map([['content-type', 'text/html']]), text: async () => '<html>bad</html>' }),
  }), /mta_sts_content_type_invalid/);
});

test('rejects invalid manifest inputs and unknown providers', async () => {
  assert.throws(() => buildManifest({ ...config, mxHost: 'localhost' }), /dns_mx_host_invalid/);
  assert.throws(() => buildManifest({ ...config, mxHost: '203.0.113.20' }), /dns_mx_host_invalid/);
  assert.throws(() => buildManifest({ ...config, ipv4: undefined, ipv6: undefined }), /dns_mx_host_without_address/);
  assert.throws(() => buildManifest({ ...config, dkim: 'v=DKIM1; k=rsa' }), /dns_dkim_invalid/);
  assert.throws(() => buildManifest({ ...config, dmarc: 'v=DMARC1' }), /dns_dmarc_invalid/);
  assert.throws(() => buildManifest({ ...config, mtaSts: 'http://mta-sts.example' }), /dns_mta_sts_invalid/);
  assert.throws(() => buildManifest({ ...config, tlsRpt: 'ftp://example' }), /dns_tls_rpt_invalid/);
  assert.throws(() => createAdapter('unknown'), /dns_provider_unknown/);
  assert.throws(() => createAdapter('cloudflare'), /cloudflare_credentials_missing/);
  assert.equal(toCloudflareRecordPayload(buildManifest(config).records.find((r) => r.type === 'MX')).priority, 10);
});

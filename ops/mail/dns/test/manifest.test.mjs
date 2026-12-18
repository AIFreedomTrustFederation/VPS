import { test } from 'node:test';
import assert from 'node:assert/strict';
import { buildManifest, validateManifest, applyManifest, createAdapter, toCloudflareRecordPayload } from '../manifest.mjs';

const config = {
  domain: 'mail.aifreedomtrust.com',
  mailHost: 'mail.aifreedomtrust.com',
  mxHost: 'mail.aifreedomtrust.com',
  ipv4: '203.0.113.10',
  spf: 'v=spf1 ip4:203.0.113.10 -all',
  dkim: 'v=DKIM1; k=rsa; p=MIIBIjANBgkqhkiG9w0BAQEFAAOCAQ8A==',
  dmarc: 'v=DMARC1; p=quarantine; rua=mailto:dmarc@aifreedomtrust.com',
  mtaSts: 'https://mta-sts.aifreedomtrust.com/.well-known/mta-sts.txt',
  tlsRpt: 'mailto:smtp-report@aifreedomtrust.com',
};

test('builds and validates a provider-neutral mail manifest with RFC-compliant owner names', () => {
  const manifest = buildManifest(config, '2026-12-17T00:00:00Z');
  assert.equal(manifest.schema, 'aift.mail.dns.v1');
  assert.equal(manifest.records.filter((record) => record.type === 'MX').length, 1);
  assert.equal(manifest.records.filter((record) => record.type === 'TXT' && /^v=spf1/i.test(record.value)).length, 1);

  const dmarcRecord = manifest.records.find((record) => record.type === 'TXT' && /^v=DMARC1/i.test(record.value));
  assert.equal(dmarcRecord?.name, '_dmarc.mail.aifreedomtrust.com');

  const stsRecord = manifest.records.find((record) => record.name === '_mta-sts.mail.aifreedomtrust.com');
  assert.equal(stsRecord?.value, 'v=STSv1; id=20261217000000');

  const rptRecord = manifest.records.find((record) => record.name === '_smtp._tls.mail.aifreedomtrust.com');
  assert.equal(rptRecord?.value, 'v=TLSRPTv1; rua=mailto:smtp-report@aifreedomtrust.com');

  const aRecord = manifest.records.find((record) => record.type === 'A');
  assert.equal(aRecord?.value, '203.0.113.10');
  assert.equal(aRecord?.proxied, false);
  assert.equal(validateManifest(manifest), true);
});

test('rejects DMARC placed on bare domain and rejects proxied mail A/AAAA records', () => {
  const badDmarc = buildManifest(config, '2026-12-17T00:00:00Z');
  const dmarcIdx = badDmarc.records.findIndex((r) => /^v=DMARC1/i.test(r.value));
  badDmarc.records[dmarcIdx] = { name: config.domain, type: 'TXT', value: config.dmarc };
  assert.throws(() => validateManifest(badDmarc), /dns_dmarc_owner_invalid/);

  const proxied = buildManifest(config, '2026-12-17T00:00:00Z');
  const aIdx = proxied.records.findIndex((r) => r.type === 'A');
  proxied.records[aIdx] = { ...proxied.records[aIdx], proxied: true };
  assert.throws(() => validateManifest(proxied), /dns_mail_host_proxied_forbidden/);
});

test('rejects duplicate SPF, unqualified or IP MX targets and missing addresses', () => {
  const duplicate = buildManifest(config);
  duplicate.records.push({ name: config.domain, type: 'TXT', value: 'v=spf1 a -all' });
  assert.throws(() => validateManifest(duplicate), /dns_spf_conflict|dns_spf_count_invalid/);

  const unqualified = { ...config, mxHost: 'localhost' };
  assert.throws(() => buildManifest(unqualified), /dns_mx_host_invalid/);

  const ipMx = { ...config, mxHost: '203.0.113.20' };
  assert.throws(() => buildManifest(ipMx), /dns_mx_host_invalid/);

  const noAddress = { ...config, ipv4: undefined, ipv6: undefined };
  assert.throws(() => buildManifest(noAddress), /dns_mx_host_without_address/);
});

test('rejects invalid DKIM, DMARC and policy URLs', () => {
  assert.throws(() => buildManifest({ ...config, dkim: 'v=DKIM1; k=rsa' }), /dns_dkim_invalid/);
  assert.throws(() => buildManifest({ ...config, dmarc: 'v=DMARC1' }), /dns_dmarc_invalid/);
  assert.throws(() => buildManifest({ ...config, mtaSts: 'http://mta-sts.example' }), /dns_mta_sts_invalid/);
  assert.throws(() => buildManifest({ ...config, tlsRpt: 'ftp://example' }), /dns_tls_rpt_invalid/);
});

test('serializes Cloudflare MX priority and unproxied A payloads cleanly', async () => {
  const manifest = buildManifest(config, '2026-12-17T00:00:00Z');
  const mxPayload = toCloudflareRecordPayload(manifest.records.find((r) => r.type === 'MX'));
  assert.deepEqual(mxPayload, {
    name: 'mail.aifreedomtrust.com',
    type: 'MX',
    content: 'mail.aifreedomtrust.com',
    priority: 10,
    ttl: 300,
  });
  const aPayload = toCloudflareRecordPayload(manifest.records.find((r) => r.type === 'A'));
  assert.equal(aPayload.proxied, false);

  const posted = [];
  const adapter = createAdapter('cloudflare', {
    token: 'cf-test-token',
    zone: 'cf-zone-123',
    fetchImpl: async (url, init = {}) => {
      if (init.method === 'POST') {
        posted.push(JSON.parse(init.body));
        return { json: async () => ({ success: true, result: {} }) };
      }
      return { json: async () => ({ success: true, result: [] }) };
    },
  });
  const applied = await applyManifest(manifest, adapter);
  assert.equal(applied.provider, 'cloudflare');
  assert.equal(posted.length, manifest.records.length);
  assert.ok(posted.some((p) => p.type === 'MX' && p.priority === 10 && p.content === 'mail.aifreedomtrust.com'));
  assert.ok(posted.some((p) => p.type === 'A' && p.proxied === false));
  assert.ok(posted.some((p) => p.type === 'TXT' && p.name === '_dmarc.mail.aifreedomtrust.com'));
});

test('applies through a provider-neutral memory adapter and rejects unknown providers', async () => {
  const manifest = buildManifest(config, '2026-12-17T00:00:00Z');
  const adapter = createAdapter('memory', { records: [] });
  const result = await applyManifest(manifest, adapter);
  assert.equal(result.provider, 'memory');
  assert.equal(result.applied, manifest.records.length);
  assert.equal((await adapter.read()).length, manifest.records.length);
  assert.throws(() => createAdapter('unknown'), /dns_provider_unknown/);
  assert.throws(() => createAdapter('cloudflare'), /cloudflare_credentials_missing/);
});

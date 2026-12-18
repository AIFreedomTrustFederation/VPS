import { test } from 'node:test';
import assert from 'node:assert/strict';
import { buildManifest, validateManifest, applyManifest, createAdapter } from '../manifest.mjs';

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

test('builds and validates a provider-neutral mail manifest', () => {
  const manifest = buildManifest(config, '2026-12-17T00:00:00Z');
  assert.equal(manifest.schema, 'aift.mail.dns.v1');
  assert.equal(manifest.records.filter((record) => record.type === 'MX').length, 1);
  assert.equal(manifest.records.filter((record) => record.type === 'TXT' && /^v=spf1/i.test(record.value)).length, 1);
  assert.equal(manifest.records.filter((record) => record.type === 'TXT' && /^v=DMARC1/i.test(record.value)).length, 1);
  assert.ok(manifest.records.some((record) => record.type === 'A' && record.value === '203.0.113.10'));
  assert.equal(validateManifest(manifest), true);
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
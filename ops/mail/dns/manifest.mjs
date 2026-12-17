// Provider-neutral Mail DNS manifest. Cloudflare is one optional adapter, not
// an architectural dependency. The manifest is validated before any apply.
export function buildManifest(config, generatedAt = new Date().toISOString()) {
  if (!config || typeof config !== 'object') throw new Error('manifest_config_required');
  const {
    domain, mailHost, mxHost, ipv4, ipv6, spf, dkim, dmarc,
    mtaSts, tlsRpt, selector = 'default', priority = 10,
  } = config;
  if (!/^[a-z0-9.-]+\.[a-z]{2,}$/i.test(domain)) throw new Error('dns_domain_invalid');
  const fqdn = (value) => typeof value === 'string' && /^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$/i.test(value);
  if (!fqdn(mailHost)) throw new Error('dns_mail_host_invalid');
  if (!fqdn(mxHost) || /^\d{1,3}(\.\d{1,3}){3}$/.test(mxHost) || /^\[/i.test(mxHost)) throw new Error('dns_mx_host_invalid');
  if (!/^\d+$/.test(String(priority)) || Number(priority) < 0 || Number(priority) > 65535) throw new Error('dns_mx_priority_invalid');
  if (!ipv4 && !ipv6) throw new Error('dns_mx_host_without_address');
  if (ipv4 && !/^\d{1,3}(\.\d{1,3}){3}$/.test(ipv4)) throw new Error('dns_a_invalid');
  if (ipv6 && !/^[0-9a-fA-F:]+$/.test(ipv6)) throw new Error('dns_aaaa_invalid');
  if (typeof spf !== 'string' || !/^v=spf1 /i.test(spf) || (spf.match(/v=spf1/gi) || []).length !== 1) {
    throw new Error('dns_spf_invalid');
  }
  if (typeof dkim !== 'string' || !dkim.includes('v=DKIM1') || !/p=[A-Za-z0-9+/=]+/.test(dkim) || /[\u0000-\u001f\u007f]/.test(dkim)) {
    throw new Error('dns_dkim_invalid');
  }
  if (typeof dmarc !== 'string' || !/^v=DMARC1/i.test(dmarc) || !/;\s*p=(none|quarantine|reject)\b/i.test(dmarc)) {
    throw new Error('dns_dmarc_invalid');
  }
  if (mtaSts && !/^https:\/\//i.test(mtaSts)) throw new Error('dns_mta_sts_invalid');
  if (tlsRpt && !/^(https:\/\/|mailto:)/i.test(tlsRpt)) throw new Error('dns_tls_rpt_invalid');

  const records = [];
  if (ipv4) records.push({ name: mailHost, type: 'A', value: ipv4 });
  if (ipv6) records.push({ name: mailHost, type: 'AAAA', value: ipv6 });
  records.push({ name: domain, type: 'MX', value: `${mxHost} ${priority}` });
  records.push({ name: domain, type: 'TXT', value: spf });
  records.push({ name: `${selector}._domainkey.${domain}`, type: 'TXT', value: dkim });
  records.push({ name: domain, type: 'TXT', value: dmarc });
  const checks = [
    'single_spf_record',
    'mx_is_fqdn_not_ip',
    'mx_has_address',
    'dmarc_present',
    'dkim_selector_present',
    'no_unqualified_targets',
  ];
  return { schema: 'aift.mail.dns.v1', domain, generatedAt, records, checks, mtaSts: mtaSts || null, tlsRpt: tlsRpt || null };
}

export function validateManifest(manifest) {
  if (!manifest || manifest.schema !== 'aift.mail.dns.v1') throw new Error('dns_manifest_schema_invalid');
  const txtByOwner = new Map();
  for (const record of manifest.records) {
    if (!record || !record.name || !record.type || !record.value) throw new Error('dns_record_incomplete');
    if (record.type === 'MX') {
      const [host, priority] = String(record.value).split(/\s+/);
      if (!fqdn(host) || /^\d{1,3}(\.\d{1,3}){3}$/.test(host) || /^\[/i.test(host)) throw new Error('dns_mx_target_invalid');
      if (!/^\d+$/.test(priority) || Number(priority) < 0 || Number(priority) > 65535) throw new Error('dns_mx_priority_invalid');
    }
    if (record.type === 'TXT') {
      if (!txtByOwner.has(record.name)) txtByOwner.set(record.name, []);
      txtByOwner.get(record.name).push(record.value);
      if (/^v=spf1/i.test(record.value) && (record.value.match(/v=spf1/gi) || []).length !== 1) {
        throw new Error('dns_spf_conflict');
      }
    }
  }
  const spf = txtByOwner.get(manifest.domain) || [];
  if (spf.filter((value) => /^v=spf1/i.test(value)).length !== 1) throw new Error('dns_spf_count_invalid');
  const dmarc = (txtByOwner.get(manifest.domain) || []).find((value) => /^v=DMARC1/i.test(value));
  if (!dmarc) throw new Error('dns_dmarc_missing');
  if (!manifest.records.some((record) => record.type === 'A' || record.type === 'AAAA')) throw new Error('dns_address_missing');
  for (const record of manifest.records) {
    if (['MX', 'CNAME', 'TXT'].includes(record.type) && /(^|\.)(localhost|local|invalid)$/i.test(record.name)) {
      throw new Error('dns_reserved_target');
    }
  }
  return true;
}

function fqdn(value) {
  return typeof value === 'string' && /^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$/i.test(value);
}

export function createAdapter(name, options = {}) {
  if (name === 'memory') {
    let records = options.records || [];
    return {
      name: 'memory',
      async read() { return records.map((record) => ({ ...record })); },
      async apply(next) { records = next.map((record) => ({ ...record })); return records.length; },
    };
  }
  if (name === 'cloudflare') {
    const token = options.token || process.env.CLOUDFLARE_API_TOKEN;
    const zone = options.zone || process.env.CLOUDFLARE_ZONE_ID;
    if (!token || !zone) throw new Error('cloudflare_credentials_missing: CLOUDFLARE_API_TOKEN and CLOUDFLARE_ZONE_ID are required');
    return {
      name: 'cloudflare',
      async read() {
        const res = await fetch(`https://api.cloudflare.com/client/v4/zones/${zone}/dns_records?per_page=100`, {
          headers: { authorization: `Bearer ${token}` },
        });
        const json = await res.json();
        if (!json.success) throw new Error('cloudflare_read_failed');
        return json.result;
      },
      async apply(records) {
        // Apply is intentionally explicit and idempotent by (name,type,content).
        const existing = await this.read();
        for (const record of records) {
          const match = existing.find((item) => item.name === record.name && item.type === record.type && item.content === record.value);
          if (match) continue;
          const res = await fetch(`https://api.cloudflare.com/client/v4/zones/${zone}/dns_records`, {
            method: 'POST',
            headers: { authorization: `Bearer ${token}`, 'content-type': 'application/json' },
            body: JSON.stringify({ name: record.name, type: record.type, content: record.value, ttl: 300 }),
          });
          const json = await res.json();
          if (!json.success) throw new Error('cloudflare_apply_failed');
        }
        return records.length;
      },
    };
  }
  throw new Error(`dns_provider_unknown:${name}`);
}

export function applyManifest(manifest, adapter) {
  if (!adapter || typeof adapter.apply !== 'function') throw new Error('dns_adapter_invalid');
  validateManifest(manifest);
  const applied = adapter.apply(manifest.records);
  return Promise.resolve(applied).then((count) => ({ provider: adapter.name, applied: count, records: manifest.records.length }));
}
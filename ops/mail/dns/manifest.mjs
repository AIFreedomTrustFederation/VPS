// Provider-neutral Mail DNS manifest. Cloudflare is one optional adapter, not
// an architectural dependency. The manifest is validated before any apply.

function fqdn(value) {
  return typeof value === 'string' && /^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$/i.test(value);
}

function mtaStsPolicyId(generatedAt, explicitId) {
  if (explicitId !== undefined && explicitId !== null && explicitId !== '') {
    const cleaned = String(explicitId).trim();
    if (!/^[A-Za-z0-9]{1,32}$/.test(cleaned)) throw new Error('dns_mta_sts_id_invalid');
    return cleaned;
  }
  const digits = String(generatedAt || new Date().toISOString()).replace(/[^0-9]/g, '').slice(0, 14);
  return digits.length >= 8 ? digits : '20261218000000';
}

export function buildManifest(config, generatedAt = new Date().toISOString()) {
  if (!config || typeof config !== 'object') throw new Error('manifest_config_required');
  const {
    domain, mailHost, mxHost, ipv4, ipv6, spf, dkim, dmarc,
    mtaSts, mtaStsId, tlsRpt, selector = 'default', priority = 10,
  } = config;

  if (!/^[a-z0-9.-]+\.[a-z]{2,}$/i.test(domain)) throw new Error('dns_domain_invalid');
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
  // Mail host A/AAAA records MUST be DNS-only (proxied: false) so SMTP/IMAPS traffic reaches the mail server directly.
  if (ipv4) records.push({ name: mailHost, type: 'A', value: ipv4, proxied: false });
  if (ipv6) records.push({ name: mailHost, type: 'AAAA', value: ipv6, proxied: false });
  records.push({ name: domain, type: 'MX', value: `${mxHost} ${priority}`, target: mxHost, priority: Number(priority) });
  records.push({ name: domain, type: 'TXT', value: spf });
  records.push({ name: `${selector}._domainkey.${domain}`, type: 'TXT', value: dkim });
  // RFC 7489: DMARC policy record MUST live at _dmarc.<domain>, never at bare <domain>.
  records.push({ name: `_dmarc.${domain}`, type: 'TXT', value: dmarc });

  const checks = [
    'single_spf_record',
    'mx_is_fqdn_not_ip',
    'mx_has_address',
    'mail_host_unproxied',
    'dmarc_at_underscore_dmarc',
    'dkim_selector_present',
    'no_unqualified_targets',
  ];

  if (mtaSts) {
    const stsId = mtaStsPolicyId(generatedAt, mtaStsId);
    records.push({ name: `_mta-sts.${domain}`, type: 'TXT', value: `v=STSv1; id=${stsId}` });
    checks.push('mta_sts_txt_present');
  }
  if (tlsRpt) {
    records.push({ name: `_smtp._tls.${domain}`, type: 'TXT', value: `v=TLSRPTv1; rua=${tlsRpt}` });
    checks.push('tls_rpt_txt_present');
  }

  return { schema: 'aift.mail.dns.v1', domain, generatedAt, records, checks, mtaSts: mtaSts || null, tlsRpt: tlsRpt || null };
}

export function validateManifest(manifest) {
  if (!manifest || manifest.schema !== 'aift.mail.dns.v1') throw new Error('dns_manifest_schema_invalid');
  const txtByOwner = new Map();
  for (const record of manifest.records) {
    if (!record || !record.name || !record.type || !record.value) throw new Error('dns_record_incomplete');
    if ((record.type === 'A' || record.type === 'AAAA') && record.proxied === true) {
      throw new Error('dns_mail_host_proxied_forbidden');
    }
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
      if (/^v=DMARC1/i.test(record.value) && record.name.toLowerCase() !== `_dmarc.${manifest.domain}`.toLowerCase()) {
        throw new Error('dns_dmarc_owner_invalid');
      }
    }
  }
  const spf = txtByOwner.get(manifest.domain) || [];
  if (spf.filter((value) => /^v=spf1/i.test(value)).length !== 1) throw new Error('dns_spf_count_invalid');
  const dmarcOwner = `_dmarc.${manifest.domain}`;
  const dmarc = (txtByOwner.get(dmarcOwner) || []).find((value) => /^v=DMARC1/i.test(value));
  if (!dmarc) throw new Error('dns_dmarc_missing');
  if (manifest.mtaSts) {
    const sts = (txtByOwner.get(`_mta-sts.${manifest.domain}`) || []).find((value) => /^v=STSv1;\s*id=[A-Za-z0-9]+/i.test(value));
    if (!sts) throw new Error('dns_mta_sts_txt_missing');
  }
  if (manifest.tlsRpt) {
    const rpt = (txtByOwner.get(`_smtp._tls.${manifest.domain}`) || []).find((value) => /^v=TLSRPTv1;\s*rua=(https:\/\/|mailto:)/i.test(value));
    if (!rpt) throw new Error('dns_tls_rpt_txt_missing');
  }
  if (!manifest.records.some((record) => record.type === 'A' || record.type === 'AAAA')) throw new Error('dns_address_missing');
  for (const record of manifest.records) {
    if (['MX', 'CNAME', 'TXT'].includes(record.type) && /(^|\.)(localhost|local|invalid)$/i.test(record.name)) {
      throw new Error('dns_reserved_target');
    }
  }
  return true;
}

export function toCloudflareRecordPayload(record) {
  if (record.type === 'MX') {
    const [host, rawPriority] = String(record.value).split(/\s+/);
    const priority = record.priority !== undefined ? Number(record.priority) : Number(rawPriority);
    return { name: record.name, type: 'MX', content: record.target || host, priority, ttl: 300 };
  }
  if (record.type === 'A' || record.type === 'AAAA') {
    return { name: record.name, type: record.type, content: record.value, proxied: false, ttl: 300 };
  }
  return { name: record.name, type: record.type, content: record.value, ttl: 300 };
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
    const fetchImpl = options.fetchImpl || globalThis.fetch;
    if (!token || !zone) throw new Error('cloudflare_credentials_missing: CLOUDFLARE_API_TOKEN and CLOUDFLARE_ZONE_ID are required');
    return {
      name: 'cloudflare',
      async read() {
        const res = await fetchImpl(`https://api.cloudflare.com/client/v4/zones/${zone}/dns_records?per_page=100`, {
          headers: { authorization: `Bearer ${token}` },
        });
        const json = await res.json();
        if (!json.success) throw new Error('cloudflare_read_failed');
        return json.result;
      },
      async apply(records) {
        // Apply is intentionally explicit and idempotent by (name,type,content,priority,proxied).
        const existing = await this.read();
        for (const record of records) {
          const payload = toCloudflareRecordPayload(record);
          const match = existing.find((item) => {
            if (item.name !== payload.name || item.type !== payload.type || item.content !== payload.content) return false;
            if (payload.type === 'MX' && Number(item.priority) !== payload.priority) return false;
            if ((payload.type === 'A' || payload.type === 'AAAA') && Boolean(item.proxied) !== false) return false;
            return true;
          });
          if (match) continue;
          const res = await fetchImpl(`https://api.cloudflare.com/client/v4/zones/${zone}/dns_records`, {
            method: 'POST',
            headers: { authorization: `Bearer ${token}`, 'content-type': 'application/json' },
            body: JSON.stringify(payload),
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

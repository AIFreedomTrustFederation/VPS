// Provider-neutral Mail DNS manifest with paginated discovery, ownership-aware
// conflict detection (on by default: unowned existing records conflict unless
// the caller explicitly opts in with allowUpdateOwnedOnly: false), dry-run planning, safe updates, automatic rollback on
// partial apply failure, authoritative readback, and RFC 8461 MTA-STS HTTPS
// policy verification.

function fqdn(value) { return typeof value === 'string' && /^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$/i.test(value); }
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
  const { domain, mailHost, mxHost, ipv4, ipv6, spf, dkim, dmarc, mtaSts, mtaStsId, tlsRpt, selector = 'default', priority = 10 } = config;
  if (!/^[a-z0-9.-]+\.[a-z]{2,}$/i.test(domain)) throw new Error('dns_domain_invalid');
  if (!fqdn(mailHost)) throw new Error('dns_mail_host_invalid');
  if (!fqdn(mxHost) || /^\d{1,3}(\.\d{1,3}){3}$/.test(mxHost) || /^\[/i.test(mxHost)) throw new Error('dns_mx_host_invalid');
  if (!/^\d+$/.test(String(priority)) || Number(priority) < 0 || Number(priority) > 65535) throw new Error('dns_mx_priority_invalid');
  if (!ipv4 && !ipv6) throw new Error('dns_mx_host_without_address');
  if (ipv4 && !/^\d{1,3}(\.\d{1,3}){3}$/.test(ipv4)) throw new Error('dns_a_invalid');
  if (ipv6 && !/^[0-9a-fA-F:]+$/.test(ipv6)) throw new Error('dns_aaaa_invalid');
  if (typeof spf !== 'string' || !/^v=spf1 /i.test(spf) || (spf.match(/v=spf1/gi) || []).length !== 1) throw new Error('dns_spf_invalid');
  if (typeof dkim !== 'string' || !dkim.includes('v=DKIM1') || !/p=[A-Za-z0-9+/=]+/.test(dkim) || /[\u0000-\u001f\u007f]/.test(dkim)) throw new Error('dns_dkim_invalid');
  if (typeof dmarc !== 'string' || !/^v=DMARC1/i.test(dmarc) || !/;\s*p=(none|quarantine|reject)\b/i.test(dmarc)) throw new Error('dns_dmarc_invalid');
  if (mtaSts && !/^https:\/\//i.test(mtaSts)) throw new Error('dns_mta_sts_invalid');
  if (tlsRpt && !/^(https:\/\/|mailto:)/i.test(tlsRpt)) throw new Error('dns_tls_rpt_invalid');
  const records = [];
  if (ipv4) records.push({ name: mailHost, type: 'A', value: ipv4, proxied: false });
  if (ipv6) records.push({ name: mailHost, type: 'AAAA', value: ipv6, proxied: false });
  records.push({ name: domain, type: 'MX', value: `${mxHost} ${priority}`, target: mxHost, priority: Number(priority) });
  records.push({ name: domain, type: 'TXT', value: spf });
  records.push({ name: `${selector}._domainkey.${domain}`, type: 'TXT', value: dkim });
  records.push({ name: `_dmarc.${domain}`, type: 'TXT', value: dmarc });
  const checks = ['single_spf_record', 'mx_is_fqdn_not_ip', 'mx_has_address', 'mail_host_unproxied', 'dmarc_at_underscore_dmarc', 'dkim_selector_present', 'no_unqualified_targets'];
  if (mtaSts) { records.push({ name: `_mta-sts.${domain}`, type: 'TXT', value: `v=STSv1; id=${mtaStsPolicyId(generatedAt, mtaStsId)}` }); checks.push('mta_sts_txt_present'); }
  if (tlsRpt) { records.push({ name: `_smtp._tls.${domain}`, type: 'TXT', value: `v=TLSRPTv1; rua=${tlsRpt}` }); checks.push('tls_rpt_txt_present'); }
  return { schema: 'aift.mail.dns.v1', domain, mailHost, mxHost, generatedAt, records, checks, mtaSts: mtaSts || null, tlsRpt: tlsRpt || null };
}

export function validateManifest(manifest) {
  if (!manifest || manifest.schema !== 'aift.mail.dns.v1') throw new Error('dns_manifest_schema_invalid');
  const txtByOwner = new Map();
  for (const record of manifest.records) {
    if (!record || !record.name || !record.type || !record.value) throw new Error('dns_record_incomplete');
    if ((record.type === 'A' || record.type === 'AAAA') && record.proxied === true) throw new Error('dns_mail_host_proxied_forbidden');
    if (record.type === 'MX') {
      const [host, priority] = String(record.value).split(/\s+/);
      if (!fqdn(host) || /^\d{1,3}(\.\d{1,3}){3}$/.test(host) || /^\[/i.test(host)) throw new Error('dns_mx_target_invalid');
      if (!/^\d+$/.test(priority) || Number(priority) < 0 || Number(priority) > 65535) throw new Error('dns_mx_priority_invalid');
    }
    if (record.type === 'TXT') {
      if (!txtByOwner.has(record.name)) txtByOwner.set(record.name, []);
      txtByOwner.get(record.name).push(record.value);
      if (/^v=spf1/i.test(record.value) && (record.value.match(/v=spf1/gi) || []).length !== 1) throw new Error('dns_spf_conflict');
      if (/^v=DMARC1/i.test(record.value) && record.name.toLowerCase() !== `_dmarc.${manifest.domain}`.toLowerCase()) throw new Error('dns_dmarc_owner_invalid');
    }
  }
  if ((txtByOwner.get(manifest.domain) || []).filter((v) => /^v=spf1/i.test(v)).length !== 1) throw new Error('dns_spf_count_invalid');
  if (!(txtByOwner.get(`_dmarc.${manifest.domain}`) || []).find((v) => /^v=DMARC1/i.test(v))) throw new Error('dns_dmarc_missing');
  if (manifest.mtaSts && !(txtByOwner.get(`_mta-sts.${manifest.domain}`) || []).find((v) => /^v=STSv1;\s*id=[A-Za-z0-9]+/i.test(v))) throw new Error('dns_mta_sts_txt_missing');
  if (manifest.tlsRpt && !(txtByOwner.get(`_smtp._tls.${manifest.domain}`) || []).find((v) => /^v=TLSRPTv1;\s*rua=(https:\/\/|mailto:)/i.test(v))) throw new Error('dns_tls_rpt_txt_missing');
  if (!manifest.records.some((r) => r.type === 'A' || r.type === 'AAAA')) throw new Error('dns_address_missing');
  for (const record of manifest.records) if (['MX', 'CNAME', 'TXT'].includes(record.type) && /(^|\.)(localhost|local|invalid)$/i.test(record.name)) throw new Error('dns_reserved_target');
  return true;
}

export function toCloudflareRecordPayload(record) {
  if (record.type === 'MX') {
    const [host, rawPriority] = String(record.value).split(/\s+/);
    const priority = record.priority !== undefined ? Number(record.priority) : Number(rawPriority);
    return { name: record.name, type: 'MX', content: record.target || host, priority, ttl: 300 };
  }
  if (record.type === 'A' || record.type === 'AAAA') return { name: record.name, type: record.type, content: record.value, proxied: false, ttl: 300 };
  return { name: record.name, type: record.type, content: record.value, ttl: 300 };
}

function normalizeExistingRecord(item) {
  return {
    id: item.id || null, name: String(item.name || '').toLowerCase(), type: String(item.type || '').toUpperCase(),
    content: item.content !== undefined ? String(item.content) : String(item.value || ''),
    priority: item.priority !== undefined ? Number(item.priority) : undefined,
    proxied: item.proxied === undefined ? undefined : Boolean(item.proxied), ttl: item.ttl || 300, comment: item.comment || null,
  };
}

function classifyTxtKind(name, content) {
  if (/^v=spf1\b/i.test(content)) return 'spf';
  if (/^v=DMARC1\b/i.test(content)) return 'dmarc';
  if (/^v=STSv1\b/i.test(content)) return 'mta-sts';
  if (/^v=TLSRPTv1\b/i.test(content)) return 'tls-rpt';
  if (/^v=DKIM1\b/i.test(content) || name.includes('._domainkey.')) return 'dkim';
  return 'generic';
}

function exactMatches(desired, existing) {
  if (existing.name !== desired.name.toLowerCase() || existing.type !== desired.type || existing.content !== desired.content) return false;
  if (desired.type === 'MX' && Number(existing.priority) !== Number(desired.priority)) return false;
  if ((desired.type === 'A' || desired.type === 'AAAA') && Boolean(existing.proxied) !== false) return false;
  return true;
}

export function planManifest(manifest, existingRecords = [], { ownedRecordIds = new Set(), allowUpdateOwnedOnly = true } = {}) {
  validateManifest(manifest);
  const existing = existingRecords.map(normalizeExistingRecord);
  const actions = [];
  const conflicts = [];
  for (const row of existing) {
    if (row.type === 'TXT' && row.name === manifest.domain.toLowerCase() && /^v=DMARC1\b/i.test(row.content)) {
      conflicts.push({ reason: 'misplaced_dmarc_on_bare_domain', existing: row });
    }
  }
  for (const record of manifest.records) {
    const payload = toCloudflareRecordPayload(record);
    const sameNameType = existing.filter((r) => r.name === payload.name.toLowerCase() && r.type === payload.type);
    if (payload.type === 'TXT') {
      const kind = classifyTxtKind(payload.name.toLowerCase(), payload.content);
      if (['spf', 'dmarc', 'mta-sts', 'tls-rpt', 'dkim'].includes(kind)) {
        const sameKind = sameNameType.filter((r) => classifyTxtKind(r.name, r.content) === kind);
        if (sameKind.length > 1) { conflicts.push({ reason: `duplicate_existing_${kind}`, desired: payload, existing: sameKind }); continue; }
        if (sameKind.length === 1) {
          const current = sameKind[0];
          if (exactMatches(payload, current)) actions.push({ op: 'noop', desired: payload, existing: current });
          else if (allowUpdateOwnedOnly && (!current.id || !ownedRecordIds.has(current.id))) conflicts.push({ reason: `unowned_singleton_${kind}_conflict`, desired: payload, existing: current });
          else if (!current.id) conflicts.push({ reason: `singleton_${kind}_conflict_no_id`, desired: payload, existing: current });
          else actions.push({ op: 'update', id: current.id, desired: payload, previous: current, reason: `update_${kind}` });
          continue;
        }
        actions.push({ op: 'create', desired: payload });
        continue;
      }
    }
    if (payload.type === 'MX') {
      const exact = sameNameType.find((r) => exactMatches(payload, r));
      if (exact) { actions.push({ op: 'noop', desired: payload, existing: exact }); continue; }
      const sameTarget = sameNameType.find((r) => r.content.toLowerCase() === payload.content.toLowerCase());
      if (sameTarget) {
        if (allowUpdateOwnedOnly && (!sameTarget.id || !ownedRecordIds.has(sameTarget.id))) conflicts.push({ reason: 'unowned_mx_priority_conflict', desired: payload, existing: sameTarget });
        else if (!sameTarget.id) conflicts.push({ reason: 'mx_priority_conflict_no_id', desired: payload, existing: sameTarget });
        else actions.push({ op: 'update', id: sameTarget.id, desired: payload, previous: sameTarget, reason: 'mx_priority_changed' });
        continue;
      }
      actions.push({ op: 'create', desired: payload });
      continue;
    }
    if (payload.type === 'A' || payload.type === 'AAAA') {
      const exact = sameNameType.find((r) => exactMatches(payload, r));
      if (exact) { actions.push({ op: 'noop', desired: payload, existing: exact }); continue; }
      const sameIp = sameNameType.find((r) => r.content === payload.content);
      if (sameIp) {
        if (!sameIp.id) conflicts.push({ reason: 'proxied_mail_host_no_id', desired: payload, existing: sameIp });
        else if (allowUpdateOwnedOnly && !ownedRecordIds.has(sameIp.id)) conflicts.push({ reason: 'unowned_proxied_mail_host_conflict', desired: payload, existing: sameIp });
        else actions.push({ op: 'update', id: sameIp.id, desired: payload, previous: sameIp, reason: 'unproxy_mail_host' });
        continue;
      }
      actions.push({ op: 'create', desired: payload });
      continue;
    }
    const exact = sameNameType.find((r) => exactMatches(payload, r));
    actions.push(exact ? { op: 'noop', desired: payload, existing: exact } : { op: 'create', desired: payload });
  }
  return { domain: manifest.domain, ok: conflicts.length === 0, actions, conflicts };
}

export function verifyAuthoritativeReadback(manifest, readbackRecords) {
  validateManifest(manifest);
  const rows = readbackRecords.map(normalizeExistingRecord);
  const missing = manifest.records.map(toCloudflareRecordPayload).filter((p) => !rows.some((r) => exactMatches(p, r)));
  const spfCount = rows.filter((r) => r.name === manifest.domain.toLowerCase() && r.type === 'TXT' && /^v=spf1\b/i.test(r.content)).length;
  const dmarcCount = rows.filter((r) => r.name === `_dmarc.${manifest.domain}`.toLowerCase() && r.type === 'TXT' && /^v=DMARC1\b/i.test(r.content)).length;
  const proxiedMailHosts = rows.filter((r) => (r.type === 'A' || r.type === 'AAAA') && r.name === (manifest.mailHost || '').toLowerCase() && r.proxied === true);
  if (missing.length > 0 || spfCount !== 1 || dmarcCount !== 1 || proxiedMailHosts.length > 0) {
    throw new Error(`dns_authoritative_readback_failed: missing=${missing.length}, spf=${spfCount}, dmarc=${dmarcCount}, proxied=${proxiedMailHosts.length}`);
  }
  return { verified: true, checkedRecords: manifest.records.length, spfCount, dmarcCount };
}

export async function verifyMtaStsHttpsPolicy(manifest, { fetchImpl = globalThis.fetch } = {}) {
  if (!manifest?.mtaSts) throw new Error('mta_sts_policy_url_missing');
  const url = String(manifest.mtaSts);
  if (!/^https:\/\//i.test(url)) throw new Error('mta_sts_https_required');
  const res = await fetchImpl(url, { redirect: 'error', headers: { accept: 'text/plain' } });
  if (!res || !res.ok) throw new Error(`mta_sts_http_failed:${res?.status || 0}`);
  const contentType = String(res.headers?.get?.('content-type') || '').toLowerCase();
  if (!contentType.startsWith('text/plain')) throw new Error('mta_sts_content_type_invalid');
  const lines = (await res.text()).split(/\r?\n/).map((l) => l.trim()).filter(Boolean);
  const fields = { version: null, mode: null, max_age: null, mx: [] };
  for (const line of lines) {
    const idx = line.indexOf(':');
    if (idx === -1) throw new Error('mta_sts_policy_syntax_invalid');
    const key = line.slice(0, idx).trim().toLowerCase();
    const val = line.slice(idx + 1).trim();
    if (key === 'mx') fields.mx.push(val.toLowerCase()); else fields[key] = val;
  }
  if (fields.version !== 'STSv1') throw new Error('mta_sts_version_invalid');
  if (!['testing', 'enforce'].includes(fields.mode)) throw new Error('mta_sts_mode_invalid');
  const maxAge = Number(fields.max_age);
  if (!Number.isInteger(maxAge) || maxAge < 86400) throw new Error('mta_sts_max_age_invalid');
  const expectedMx = String(manifest.mxHost || '').toLowerCase();
  const mxMatches = fields.mx.some((p) => p === expectedMx || (p.startsWith('*.') && expectedMx.endsWith(p.slice(1))));
  if (!expectedMx || !mxMatches) throw new Error('mta_sts_mx_mismatch');
  return { verified: true, url, version: fields.version, mode: fields.mode, maxAge, mx: fields.mx };
}

export function createAdapter(name, options = {}) {
  if (name === 'memory') {
    let nextId = 1;
    let records = (options.records || []).map((r) => ({ id: r.id || `mem-${nextId++}`, ...toCloudflareRecordPayload(r), ...(r.proxied !== undefined ? { proxied: r.proxied } : {}) }));
    return {
      name: 'memory',
      async read() { return records.map((r) => ({ ...r })); },
      async create(payload) { if (options.failOnCreate && options.failOnCreate(payload)) throw new Error('memory_create_failed'); const created = { id: `mem-${nextId++}`, ...payload }; records.push(created); return created; },
      async update(id, payload) { if (options.failOnUpdate && options.failOnUpdate(id, payload)) throw new Error('memory_update_failed'); const idx = records.findIndex((r) => r.id === id); if (idx === -1) throw new Error('memory_record_not_found'); records[idx] = { ...records[idx], ...payload, id }; return records[idx]; },
      async remove(id) { records = records.filter((r) => r.id !== id); return true; },
      async apply(next) { records = next.map((r) => ({ id: r.id || `mem-${nextId++}`, ...toCloudflareRecordPayload(r) })); return records.length; },
    };
  }
  if (name === 'cloudflare') {
    const token = options.token || process.env.CLOUDFLARE_API_TOKEN;
    const zone = options.zone || process.env.CLOUDFLARE_ZONE_ID;
    const fetchImpl = options.fetchImpl || globalThis.fetch;
    if (!token || !zone) throw new Error('cloudflare_credentials_missing: CLOUDFLARE_API_TOKEN and CLOUDFLARE_ZONE_ID are required');
    const authHeaders = { authorization: `Bearer ${token}`, 'content-type': 'application/json' };
    return {
      name: 'cloudflare',
      async read() {
        const all = []; let page = 1; let totalPages = 1;
        while (page <= totalPages) {
          const res = await fetchImpl(`https://api.cloudflare.com/client/v4/zones/${zone}/dns_records?per_page=100&page=${page}`, { headers: { authorization: `Bearer ${token}` } });
          const json = await res.json();
          if (!json.success) throw new Error('cloudflare_read_failed');
          if (Array.isArray(json.result)) all.push(...json.result);
          const reportedTotal = Number(json.result_info?.total_pages || 1);
          totalPages = Number.isInteger(reportedTotal) && reportedTotal >= 1 ? reportedTotal : 1;
          page += 1;
          if (page > 100) throw new Error('cloudflare_pagination_limit_exceeded');
        }
        return all;
      },
      async create(payload) { const res = await fetchImpl(`https://api.cloudflare.com/client/v4/zones/${zone}/dns_records`, { method: 'POST', headers: authHeaders, body: JSON.stringify(payload) }); const json = await res.json(); if (!json.success) throw new Error('cloudflare_apply_failed'); return json.result; },
      async update(id, payload) { const res = await fetchImpl(`https://api.cloudflare.com/client/v4/zones/${zone}/dns_records/${id}`, { method: 'PUT', headers: authHeaders, body: JSON.stringify(payload) }); const json = await res.json(); if (!json.success) throw new Error('cloudflare_update_failed'); return json.result; },
      async remove(id) { const res = await fetchImpl(`https://api.cloudflare.com/client/v4/zones/${zone}/dns_records/${id}`, { method: 'DELETE', headers: { authorization: `Bearer ${token}` } }); const json = await res.json(); if (!json.success) throw new Error('cloudflare_delete_failed'); return true; },
    };
  }
  throw new Error(`dns_provider_unknown:${name}`);
}

export async function applyManifest(manifest, adapter, options = {}) {
  if (!adapter || typeof adapter.read !== 'function') throw new Error('dns_adapter_invalid');
  validateManifest(manifest);
  const existing = await adapter.read();
  const plan = planManifest(manifest, existing, options);
  if (!plan.ok) { const err = new Error(`dns_reconciliation_conflicts:${plan.conflicts.map((c) => c.reason).join(',')}`); err.conflicts = plan.conflicts; throw err; }
  if (options.dryRun) return { provider: adapter.name, dryRun: true, applied: 0, plan, records: manifest.records.length };
  const journal = [];
  let appliedCount = 0;
  try {
    for (const action of plan.actions) {
      if (action.op === 'noop') continue;
      if (action.op === 'create') { const created = await adapter.create(action.desired); journal.push({ op: 'create', id: created?.id || null }); appliedCount += 1; }
      else if (action.op === 'update') { await adapter.update(action.id, action.desired); journal.push({ op: 'update', id: action.id, previous: action.previous }); appliedCount += 1; }
    }
  } catch (applyErr) {
    const rollbackErrors = [];
    for (const entry of journal.reverse()) {
      try {
        if (entry.op === 'create' && entry.id && typeof adapter.remove === 'function') await adapter.remove(entry.id);
        else if (entry.op === 'update' && entry.id && typeof adapter.update === 'function') {
          await adapter.update(entry.id, { name: entry.previous.name, type: entry.previous.type, content: entry.previous.content, ttl: entry.previous.ttl || 300, ...(entry.previous.priority !== undefined ? { priority: entry.previous.priority } : {}), ...(entry.previous.proxied !== undefined ? { proxied: entry.previous.proxied } : {}) });
        }
      } catch (rbErr) { rollbackErrors.push(String(rbErr?.message || rbErr)); }
    }
    const wrapped = new Error(`dns_apply_failed_rolled_back:${applyErr.message}`);
    wrapped.cause = applyErr; wrapped.rolledBackCount = journal.length; wrapped.rollbackErrors = rollbackErrors;
    throw wrapped;
  }
  const afterRecords = await adapter.read();
  const readback = verifyAuthoritativeReadback(manifest, afterRecords);
  return { provider: adapter.name, dryRun: false, applied: appliedCount, records: manifest.records.length, plan, readback };
}

// Allowlist logger. It can only emit known field names with short, simple
// values, so a subject, body, link, address or upstream error text cannot reach
// the logs even by mistake. Anything else is dropped, not truncated.
const FIELDS = new Set(['event', 'reqId', 'result', 'status', 'reason', 'rcpt', 'bytes', 'code', 'queue', 'count', 'cap', 'ms', 'attempt', 'disabled', 'listen']);
const SAFE_STRING = /^[A-Za-z0-9_.:\-/]{0,64}$/;

export function sanitize(fields) {
  const out = {};
  for (const [key, value] of Object.entries(fields || {})) {
    if (!FIELDS.has(key)) continue;
    if (typeof value === 'number' && Number.isFinite(value)) out[key] = value;
    else if (typeof value === 'boolean') out[key] = value;
    else if (typeof value === 'string' && SAFE_STRING.test(value)) out[key] = value;
  }
  return out;
}

export function createLogger(sink = (line) => process.stdout.write(`${line}\n`), clock = () => Date.now()) {
  return {
    log(event, fields = {}) {
      const safeEvent = SAFE_STRING.test(String(event)) ? String(event) : 'invalid_event';
      sink(JSON.stringify({ ts: new Date(clock()).toISOString(), ...sanitize({ ...fields, event: safeEvent }) }));
    },
  };
}

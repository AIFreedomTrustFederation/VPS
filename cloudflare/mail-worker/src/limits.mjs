// Per-recipient caps and the warm-up daily budget. Same numbers as
// ops/mail/relay/src/limits.mjs. On the Workers Free plan Email Sending reaches only
// verified destination addresses, so these are defence in depth, not the main control.
export const HOUR_MS = 60 * 60 * 1000;
export const DAY_MS = 24 * HOUR_MS;

export const PER_RECIPIENT_PER_HOUR = 5;
export const PER_RECIPIENT_PER_DAY = 10;
export const PER_RECIPIENT_SPACING_MS = 60 * 1000;

// Days since warm-up start -> max messages per UTC day.
export const DEFAULT_WARMUP_SCHEDULE = [
  { fromDay: 0, cap: 10 },
  { fromDay: 7, cap: 30 },
  { fromDay: 14, cap: 100 },
  { fromDay: 21, cap: 300 },
];
export const WARMUP_DAYS = 35;

export function utcDay(ms) {
  return new Date(ms).toISOString().slice(0, 10);
}

export function recipientDecision(sendTimes, nowMs) {
  const last = sendTimes.length ? Math.max(...sendTimes) : null;
  if (last !== null && nowMs - last < PER_RECIPIENT_SPACING_MS) return 'recipient_spacing';
  if (sendTimes.filter((t) => t > nowMs - HOUR_MS).length >= PER_RECIPIENT_PER_HOUR) return 'recipient_hourly_cap';
  if (sendTimes.length >= PER_RECIPIENT_PER_DAY) return 'recipient_daily_cap';
  return null;
}

// warmupStart: 'YYYY-MM-DD' (UTC) or null. With no start date the cap stays at the most
// conservative value, so a forgotten setting fails safe.
export function dailyCap(nowMs, { warmupStart = null, steadyCap = 1000, schedule = DEFAULT_WARMUP_SCHEDULE } = {}) {
  const first = schedule[0].cap;
  if (!warmupStart) return first;
  const startMs = Date.parse(`${warmupStart}T00:00:00Z`);
  if (!Number.isFinite(startMs)) return first;
  const day = Math.floor((Date.parse(`${utcDay(nowMs)}T00:00:00Z`) - startMs) / DAY_MS);
  if (day < 0) return 0; // warm-up not started yet: send nothing
  if (day >= WARMUP_DAYS) return steadyCap;
  let cap = first;
  for (const step of schedule) if (day >= step.fromDay) cap = step.cap;
  return Math.min(cap, steadyCap);
}

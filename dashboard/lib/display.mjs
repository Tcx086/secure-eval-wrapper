// Shared presentation primitives only; authority-specific models live separately.
export const pick = (value, names) => Object.fromEntries(names.map(name => [name, value?.[name] ?? null]));
export const epoch = value => value == null ? NaN : typeof value === 'number' ? value : Date.parse(value);
export function freshness(value, now, staleAfter = 300000, meaning = 'artifact timestamp') {
  const parsed = epoch(value), ms = Math.abs(parsed) <= 8640000000000000 ? parsed : NaN, age = now - ms;
  return { timestamp: Number.isFinite(ms) ? new Date(ms).toISOString() : null,
    age_ms: Number.isFinite(age) ? age : null, meaning,
    state: !Number.isFinite(age) ? 'UNKNOWN' : age < -5000 ? 'CLOCK_SKEW' : age > staleAfter ? 'STALE' : 'FRESH' };
}
export function bounded(value, depth = 0) {
  if (depth > 12) return 'TRUNCATED_DEPTH';
  if (typeof value === 'string') return value.slice(0, 1000);
  if (Array.isArray(value)) return [...value.slice(0, 64).map(v => bounded(v, depth + 1)), ...(value.length > 64 ? ['TRUNCATED_RECORDS'] : [])];
  if (value && typeof value === 'object') return Object.fromEntries(Object.entries(value).slice(0, 96)
    .filter(([k]) => !/secret|password|credential|token|environment|command|deployment|private_key/i.test(k))
    .map(([k, v]) => [k.slice(0, 160), bounded(v, depth + 1)]));
  return value ?? null;
}

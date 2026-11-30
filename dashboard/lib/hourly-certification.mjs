// Display-only projection. Native states/certificates and their rules are never changed.
const HOUR = 3600000;
const states = new Set(['READY', 'ACTIVE', 'COMPLETED', 'FAILED', 'BLOCKED_PREDECESSOR', 'TERMINAL_UNCERTIFIED', 'PARTIAL_START']);
const hash = value => typeof value === 'string' && /^[a-f0-9]{64}$/.test(value);
const key = identity => JSON.stringify(Object.entries(identity).sort(([a], [b]) => a.localeCompare(b)));
const validIdentity = identity => identity && !Array.isArray(identity) && typeof identity === 'object'
  && Object.values(identity).every(v => typeof v === 'string' || Number.isSafeInteger(v))
  && Number.isSafeInteger(identity.start_ms) && Number.isSafeInteger(identity.end_ms)
  && identity.start_ms % HOUR === 0 && identity.end_ms - identity.start_ms === HOUR;
const counts = () => ({ passed: 0, failed: 0, uncertified: 0, blocked: 0, ready: 0, active: 0, unobserved: 0, retained_failures: 0 });
const field = { COMPLETED: 'passed', FAILED: 'failed', TERMINAL_UNCERTIFIED: 'uncertified', PARTIAL_START: 'uncertified', BLOCKED_PREDECESSOR: 'blocked', READY: 'ready', ACTIVE: 'active' };
export const unavailableHours = reason => ({ state: 'UNKNOWN', reason, hours: [], full_hours: null, boundary_hours: null,
  authority: 'Worker-reported metadata; certificates are not reverified by the dashboard.' });

export function projectHourlyCertification(contract, entries, now, recovery = null) {
  if (!contract || !Number.isSafeInteger(contract.start_ms) || !Number.isSafeInteger(contract.end_ms)
    || contract.end_ms <= contract.start_ms || !Array.isArray(contract.expected_segments)
    || !contract.expected_segments.length || contract.expected_segments.length > 4096) return unavailableHours('INVALID_OR_MISSING_NATIVE_CONTRACT');
  const expected = new Map(), groups = new Map();
  for (const identity of contract.expected_segments) {
    if (!validIdentity(identity) || identity.run_id !== contract.run_id
      || identity.end_ms <= contract.start_ms || identity.start_ms >= contract.end_ms
      || expected.has(key(identity))) return unavailableHours('INVALID_OR_DUPLICATE_EXPECTED_IDENTITY');
    expected.set(key(identity), identity);
    const interval = `${identity.start_ms}:${identity.end_ms}`;
    if (!groups.has(interval)) groups.set(interval, { start_ms: identity.start_ms, end_ms: identity.end_ms, expected: 0,
      coverage: identity.start_ms < contract.start_ms || identity.end_ms > contract.end_ms ? 'PARTIAL_BOUNDARY' : 'FULL_HOUR',
      covered_ms: Math.min(identity.end_ms, contract.end_ms) - Math.max(identity.start_ms, contract.start_ms),
      ...counts(), findings: [], findings_total: 0 });
    groups.get(interval).expected++;
  }
  const observed = new Map();
  for (const entry of entries) {
    const identity = entry?.job?.identity;
    if (!validIdentity(identity) || !expected.has(key(identity)) || observed.has(key(identity))
      || entry.schema_version !== 'v2-certification-state-v1' || !hash(entry.id) || !states.has(entry.state)
      || (entry.recorded_file !== undefined && entry.recorded_file !== `${entry.id}.json`)
      || (entry.state === 'PARTIAL_START' && !(identity.start_ms < contract.continuous_session?.start_ms && contract.continuous_session.start_ms < identity.end_ms))
      || (entry.state === 'COMPLETED' && !hash(entry.certificate_hash))) return unavailableHours('INVALID_OR_FOREIGN_WORKER_STATE');
    observed.set(key(identity), entry);
  }
  const recovered = new Set(recovery?.state === 'VERIFIED' ? recovery.recovered : []);
  for (const [identityKey, identity] of expected) {
    const row = groups.get(`${identity.start_ms}:${identity.end_ms}`), entry = observed.get(identityKey);
    if (!entry) { row.unobserved++; continue; }
    if (entry.state === 'FAILED' && recovered.has(entry.id)) { row.passed++; row.recovered = (row.recovered ?? 0) + 1; }
    else row[field[entry.state]]++;
    if (entry.first_failure) row.retained_failures++;
    if (['FAILED', 'TERMINAL_UNCERTIFIED', 'BLOCKED_PREDECESSOR', 'PARTIAL_START'].includes(entry.state) || entry.first_failure) {
      row.findings_total++;
      if (row.findings.length < 8) row.findings.push({ venue: identity.venue, product: identity.product, instrument: identity.instrument,
        state: entry.state, reason: (typeof entry.reason === 'string' ? entry.reason : JSON.stringify(entry.reason ?? null)).slice(0, 240),
        first_failure: entry.first_failure ? String(entry.first_failure).slice(0, 240) : null,
        evidence: `certification-worker/states/${entry.id}.json` });
    }
  }
  const hours = [...groups.values()].sort((a, b) => a.start_ms - b.start_ms);
  for (const row of hours) row.result = row.failed ? 'FAIL' : row.uncertified ? 'UNCERTIFIED' : row.blocked ? 'BLOCKED'
    : row.end_ms > now ? row.start_ms <= now ? 'IN_PROGRESS' : 'NOT_DUE'
      : row.ready || row.active ? 'PENDING' : row.passed === row.expected ? 'PASS' : 'UNKNOWN';
  const full = hours.filter(row => row.coverage === 'FULL_HOUR'), closed = full.filter(row => row.end_ms <= now);
  const boundary = hours.filter(row => row.coverage === 'PARTIAL_BOUNDARY');
  return { state: 'AVAILABLE', reason: null, hours,
    full_hours: { closed: closed.length, passed: closed.filter(r => r.result === 'PASS').length,
      failed: closed.filter(r => r.result === 'FAIL').length, uncertified: closed.filter(r => r.result === 'UNCERTIFIED').length,
      blocked: closed.filter(r => r.result === 'BLOCKED').length, pending: closed.filter(r => r.result === 'PENDING').length,
      unknown: closed.filter(r => r.result === 'UNKNOWN').length, passed_segments: closed.reduce((n, r) => n + r.passed, 0),
      failed_segments: closed.reduce((n, r) => n + r.failed, 0),
      recovered_segments: closed.reduce((n, r) => n + (r.recovered ?? 0), 0) },
    boundary_hours: { total: boundary.length, observed: boundary.filter(r => r.start_ms <= now).length,
      passed_segments: boundary.reduce((n, r) => n + r.passed, 0), failed_segments: boundary.reduce((n, r) => n + r.failed, 0),
      uncertified_segments: boundary.reduce((n, r) => n + r.uncertified, 0) },
    note: 'Full-hour statistics exclude only intervals extending outside the declared native acquisition window. Boundary evidence and any additional integrity/source failures remain authoritative; exclusion is not a PASS or a native-rule exemption.',
    authority: recovery?.state === 'VERIFIED' ? 'Worker metadata plus an independent full byte audit recovery receipt. Recovered PASS retains the original FAILED state and finding; this is not whole-run acceptance.' : 'Worker-reported metadata; certificates are not reverified by the dashboard. Up to 8 finding details per hour; full evidence remains on the host.' };
}

import { createHash } from 'node:crypto';
import { readContinuousContract } from './continuous-contract.mjs';
import { projectHourlyCertification } from './hourly-certification.mjs';
const HOUR = 3600000, GRACE = 600000;
const canonical = value => JSON.stringify(value, Object.keys(value).sort());
const idOf = identity => createHash('sha256').update(canonical(identity)).digest('hex');
const producer = i => ['MBP_L2', 'TRADE_TAPE'].includes(i.capability) ? `${i.venue}:${i.capability}` : i.venue;

// Operational projection only. All native counts, failures and certificates remain intact.
export function certificationHealth(reader, root, contract, status, now) {
  const fallback = reason => ({ state: 'UNKNOWN', reason, debt: status?.total_unresolved_debt ?? null,
    failure: status?.failure ?? null, startup_uncertified: 0, grace_ms: GRACE });
  const session = contract?.continuous_session?.start_ms;
  if (!Number.isSafeInteger(session) || now < session) return fallback('NOT_CONTINUOUS');
  const firstFullStart = Math.ceil(session / HOUR) * HOUR;
  const firstDeadline = firstFullStart + HOUR + GRACE;
  const startup = readContinuousContract(reader, root, session).data;
  if (!startup || startup.run_id !== contract.run_id || startup.continuous_session?.start_ms !== session)
    return fallback('STARTUP_CONTRACT_UNAVAILABLE');
  const initial = startup.expected_segments?.filter(i => i.start_ms < session && session < i.end_ms) ?? [];
  if (initial.length > 64) return fallback('STARTUP_INVENTORY_LIMIT');
  const startupRows = initial.map(i => reader.read(root, `certification-worker/states/${idOf(i)}.json`, { limit: 16384 }).data);
  const present = startupRows.filter(Boolean);
  const startupView = projectHourlyCertification(startup, present, now);
  if (startupView.state !== 'AVAILABLE' || present.some(e => e.id !== idOf(e.job.identity)))
    return fallback('INVALID_STARTUP_EVIDENCE');
  // Legacy generic failures do not prove a clean prefix. Retain them as
  // UNCERTIFIED boundary findings, never as PASS or native PARTIAL_START.
  const excluded = present.filter(e => e.state === 'TERMINAL_UNCERTIFIED'
    && e.reason === `${producer(e.job.identity)}:PRODUCER_FAILED` && e.first_failure === e.reason);
  const recent = reader.read(root, 'certification-worker/recent-states.json', { limit: 16*1024*1024 }).data;
  if (!recent && !status && now < firstDeadline)
    return { state: 'WARMING_UP', debt: 0, failure: null, startup_uncertified: 0, first_full_deadline_ms: firstDeadline, grace_ms: GRACE };
  if (recent?.schema_version !== 'v2-recent-certification-states-v1' || !Array.isArray(recent.entries) || recent.entries.length > 1024)
    return fallback('RECENT_STATES_UNAVAILABLE');
  const fields = ['completed', 'durable_failed', 'blocked_predecessor', 'terminal_uncertified', 'runnable_ready', 'runnable_active', 'total_unresolved_debt'];
  if (fields.some(k => !Number.isSafeInteger(status?.[k]) || status[k] < 0)
    || status.total_unresolved_debt !== status.durable_failed + status.blocked_predecessor + status.terminal_uncertified + status.runnable_ready + status.runnable_active
    || excluded.length > status.terminal_uncertified) return fallback('WORKER_COUNTER_DISAGREEMENT');
  const contracts = [contract];
  if (Math.floor((now-HOUR)/86400000) !== Math.floor(now/86400000) && now-HOUR >= session) {
    const previous = readContinuousContract(reader, root, now-HOUR).data;
    if (!previous || previous.run_id !== contract.run_id) return fallback('PREVIOUS_DAY_UNAVAILABLE');
    contracts.push(previous);
  }
  let overdueMissing = 0, overdueQueued = 0, fullFailure = false;
  for (const c of contracts) {
    const rows = recent.entries.filter(e => !(e?.job?.identity?.end_ms <= c.start_ms || e?.job?.identity?.start_ms >= c.end_ms));
    const view = projectHourlyCertification(c, rows, now);
    if (view.state !== 'AVAILABLE') return fallback('INVALID_FULL_HOUR_EVIDENCE');
    fullFailure ||= rows.some(e => e.job.identity.start_ms >= firstFullStart && e.first_failure);
    for (const hour of view.hours) if (hour.coverage === 'FULL_HOUR' && now >= hour.end_ms + GRACE) {
      overdueMissing += hour.unobserved;
      overdueQueued += hour.ready + hour.active;
    }
  }
  // Missing or duplicate/foreign rows cannot cancel a native fault.
  const seen = new Set();
  for (const e of recent.entries) {
    if (!e?.job?.identity || e.job.identity.run_id !== contract.run_id || e.id !== idOf(e.job.identity) || seen.has(e.id))
      return fallback('FOREIGN_OR_DUPLICATE_RECENT_STATE');
    seen.add(e.id);
  }
  if (recent.entries.filter(e => e.state === 'READY').length !== status.runnable_ready
    || recent.entries.filter(e => e.state === 'ACTIVE').length !== status.runnable_active) return fallback('RUNNABLE_INVENTORY_INCOMPLETE');
  const otherTerminal = status.terminal_uncertified - excluded.length;
  const legacyStartupOnly = excluded.some(e => e.first_failure === status.failure)
    && !status.durable_failed && !status.blocked_predecessor && !otherTerminal && !fullFailure;
  const failure = legacyStartupOnly ? null : status.failure;
  // READY/ACTIVE work is expected until the fixed deadline. Native failures are immediate.
  // Cumulative expected inventory prevents a missing old day from disappearing
  // when recent-state/day windows roll forward. Current non-overdue jobs may
  // conservatively reduce this lower bound; the per-hour check remains exact.
  const perHour = contract.expected_segments.filter(i => i.start_ms === Math.floor(contract.start_ms / HOUR) * HOUR).length;
  const dueHours = Math.max(0, Math.floor((now - GRACE - firstFullStart) / HOUR));
  const fullObserved = status.completed + status.durable_failed + status.blocked_predecessor + otherTerminal + status.runnable_ready + status.runnable_active;
  overdueMissing = Math.max(overdueMissing, dueHours * perHour - fullObserved);
  const debt = status.durable_failed + status.blocked_predecessor + otherTerminal + overdueQueued + overdueMissing;
  return { state: failure || debt ? 'ATTENTION' : now < firstDeadline ? 'WARMING_UP' : 'ON_SCHEDULE',
    debt, failure, startup_uncertified: excluded.length + present.filter(e => e.state === 'PARTIAL_START').length,
    startup_classification: excluded.length ? 'LEGACY_UNCERTIFIED_BOUNDARY' : 'PARTIAL_START',
    first_full_deadline_ms: firstDeadline, grace_ms: GRACE, overdue_missing: overdueMissing,
    note: 'Startup boundary is not certified. Native evidence is retained; full-hour deadlines and other faults remain enforced.' };
}

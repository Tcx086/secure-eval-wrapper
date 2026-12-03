import { createHash } from 'node:crypto';
import { createArtifactReader, V2_CONTRACT_BYTES } from './microstructure-readers.mjs';
import { readContinuousContract } from './continuous-contract.mjs';
import { projectHourlyCertification, unavailableHours } from './hourly-certification.mjs';
const DAY = 86400000;
const dayText = ms => Number.isSafeInteger(ms) && Number.isFinite(new Date(ms).getTime()) ? new Date(ms).toISOString().slice(0, 10) : null;
const idOf = identity => createHash('sha256').update(JSON.stringify(identity, Object.keys(identity).sort())).digest('hex');

export function hourlyHistoryScope(contract) {
  const start = contract?.continuous_session?.start_ms;
  if (!Number.isSafeInteger(start) || !Number.isSafeInteger(contract?.start_ms)) return null;
  return { run_id: contract.run_id, first_date: dayText(start), current_date: dayText(contract.start_ms), timezone: 'UTC' };
}

// One requested day only. No directory walk, market-data reads, certificate replay,
// subprocess, or whole-session recount. Keep at most four projections for 30 seconds.
export function createHourlyHistory({ reader = createArtifactReader() } = {}) {
  const cache = new Map();
  return (root, date, now) => {
    const current = readContinuousContract(reader, root, now).data;
    const scope = hourlyHistoryScope(current);
    const result = hourly => ({ schema_version: 'collector-hourly-history-v1', run_id: scope?.run_id ?? null,
      date, captured_at: new Date(now).toISOString(), scope, hourly });
    const day = /^\d{4}-\d{2}-\d{2}$/.test(date ?? '') ? Date.parse(`${date}T00:00:00Z`) : NaN;
    if (!scope || !Number.isSafeInteger(day) || dayText(day) !== date || date < scope.first_date || date > scope.current_date)
      return result(unavailableHours('DATE_OUTSIDE_SELECTED_SESSION'));
    const key = `${root}:${scope.run_id}:${current.continuous_session.start_ms}:${current.commit_sha}:${date}`;
    const cached = cache.get(key);
    if (cached && now >= cached.at && now - cached.at < 30000) return cached.value;
    const contract = reader.read(root, `run-contracts/${day}.json`, { limit: V2_CONTRACT_BYTES }).data;
    let hourly;
    if (contract?.schema_version !== 'microstructure-v2-run-contract-v1' || contract.run_id !== scope.run_id
        || contract.commit_sha !== current.commit_sha || contract.continuous_session?.start_ms !== current.continuous_session.start_ms
        || contract.start_ms !== Math.max(day, current.continuous_session.start_ms) || contract.end_ms !== day + DAY
        || !Array.isArray(contract.expected_segments) || contract.expected_segments.length > 1024)
      hourly = unavailableHours('DAILY_CONTRACT_UNAVAILABLE_OR_INVALID');
    else {
      hourly = projectHourlyCertification(contract, [], now);
      if (hourly.state === 'AVAILABLE') {
        const rows = [];
        for (const identity of contract.expected_segments) {
          const id = idOf(identity), name = `${id}.json`;
          const receipt = reader.read(root, `certification-worker/states/${name}`, { limit: 16384 });
          // Missing records remain missing in the projection; malformed/unreadable
          // records invalidate the view instead of silently shrinking the denominator.
          if (!receipt.available && receipt.error === 'ENOENT') continue;
          if (!receipt.available || receipt.data?.id !== id || !receipt.data?.job?.identity
              || idOf(receipt.data.job.identity) !== id) { hourly = unavailableHours('WORKER_STATE_UNAVAILABLE_OR_INVALID'); break; }
          rows.push({ ...receipt.data, recorded_file: name });
        }
        if (hourly.state === 'AVAILABLE') hourly = projectHourlyCertification(contract, rows, now);
      }
    }
    const value = result(hourly);
    if (cache.size >= 4 && !cache.has(key)) cache.delete(cache.keys().next().value);
    cache.set(key, { at: now, value });
    return value;
  };
}

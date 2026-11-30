import { describeSource } from './freshness.mjs';
import { readJson } from './readers.mjs';

const HOUR = 3_600_000;
const MINUTE = 60_000;
const HEALTH_GRACE = 5 * 60_000;
const HISTORY_LIMIT = 32;
const HEALTH_FIELDS = [
  'events_received',
  'rows_landed',
  'files_written',
  'queue_depth',
  'max_queue_depth',
  'spool_depth',
  'disk_free'
];

const has = (object, key) => object !== null && typeof object === 'object'
  && Object.prototype.hasOwnProperty.call(object, key);

const elapsed = (start, now) => {
  const value = Date.parse(start);
  return Number.isFinite(value) ? Math.max(0, now - value) : null;
};

const remaining = (end, now) => {
  const value = Date.parse(end);
  return Number.isFinite(value) ? Math.max(0, value - now) : null;
};

function workerCounts(health) {
  const workers = Array.isArray(health?.data?.worker_states) ? health.data.worker_states : null;
  if (workers === null) return { active_workers: null, connected_no_event_workers: null, failed_workers: null };
  const snapshotAt = Date.parse(health.data?.timestamp);
  const lastEvents = Object.entries(health.data?.last_event_by_lane ?? {});
  const stateOf = worker => worker?.state === 'FAILED' && Number.isFinite(snapshotAt)
    && lastEvents.some(([lane, timestamp]) => lane.startsWith(`${worker.venue}|${worker.market_type}|`)
      && Math.abs(snapshotAt - Date.parse(timestamp)) <= HEALTH_GRACE)
    ? 'CONNECTED_ACTIVE'
    : worker?.state;
  const count = state => workers.filter(worker => stateOf(worker) === state).length;
  return {
    active_workers: count('CONNECTED_ACTIVE'),
    connected_no_event_workers: count('CONNECTED_NO_EVENTS'),
    failed_workers: count('FAILED')
  };
}

function metric(value, source) {
  return {
    value,
    state: value === null || value === undefined ? 'UNAVAILABLE' : source.state,
    captured_at: source.captured_at,
    file_mtime: source.file_mtime,
    age_ms: source.age_ms
  };
}

function pipelineModel(health, source) {
  const workers = workerCounts(health);
  const output = Object.fromEntries(Object.entries(workers).map(([name, value]) => [name, metric(value, source)]));
  for (const name of HEALTH_FIELDS) {
    output[name] = metric(health.available && has(health.data, name) ? health.data[name] : null, source);
  }
  return output;
}

export const createRollingHistory = () => ({ run_key: null, samples: [] });

const warming = () => ({
  state: 'WARMING_UP',
  ingestion_per_s: null,
  landing_per_s: null,
  service_margin_per_s: null,
  backlog_growth_per_s: null,
  queue_slope_per_s: null
});

function rollingWindow(samples, windowMs) {
  const current = samples.at(-1);
  if (!current) return warming();
  const baseline = samples.findLast(sample => sample.timestamp <= current.timestamp - windowMs);
  if (!baseline || current.timestamp - baseline.timestamp > windowMs + MINUTE) return warming();
  const seconds = (current.timestamp - baseline.timestamp) / 1000;
  if (seconds <= 0) return warming();
  const ingestion = (current.events_received - baseline.events_received) / seconds;
  const landing = (current.rows_landed - baseline.rows_landed) / seconds;
  return {
    state: 'AVAILABLE',
    ingestion_per_s: ingestion,
    landing_per_s: landing,
    service_margin_per_s: landing - ingestion,
    backlog_growth_per_s: ingestion - landing,
    queue_slope_per_s: (current.queue_depth - baseline.queue_depth) / seconds
  };
}

function recordSample(history, health, runKey) {
  const sample = {
    timestamp: Date.parse(health?.timestamp),
    events_received: health?.events_received,
    rows_landed: health?.rows_landed,
    queue_depth: health?.queue_depth
  };
  if (!Object.values(sample).every(Number.isFinite)) return;

  if (history.run_key !== null && runKey !== null && history.run_key !== runKey) history.samples.length = 0;
  if (runKey !== null) history.run_key = runKey;
  const previous = history.samples.at(-1);
  if (previous && (sample.timestamp < previous.timestamp
    || sample.events_received < previous.events_received
    || sample.rows_landed < previous.rows_landed)) history.samples.length = 0;
  if (history.samples.at(-1)?.timestamp === sample.timestamp) history.samples[history.samples.length - 1] = sample;
  else history.samples.push(sample);
  if (history.samples.length > HISTORY_LIMIT) history.samples.splice(0, history.samples.length - HISTORY_LIMIT);
}

function capacityState(window) {
  if (window.state !== 'AVAILABLE') return 'WARMING_UP';
  if (window.backlog_growth_per_s > 0 && window.queue_slope_per_s > 0) return 'BACKLOG_GROWING';
  const tightMargin = 0.05 * Math.max(window.ingestion_per_s, window.landing_per_s, 1);
  return window.service_margin_per_s <= tightMargin || window.queue_slope_per_s > 0
    ? 'CAPACITY_TIGHT'
    : 'CAPACITY_OK';
}

export function rollingCapacity(history, health, runKey, now = Date.now()) {
  if (health) recordSample(history, health, runKey);
  const oneMinute = rollingWindow(history.samples, MINUTE);
  const fiveMinutes = rollingWindow(history.samples, 5 * MINUTE);
  const landingAt = Date.parse(health?.last_landing_time);
  return {
    state: capacityState(fiveMinutes),
    one_minute: oneMinute,
    five_minutes: fiveMinutes,
    last_landing_age_ms: Number.isFinite(landingAt) ? Math.max(0, now - landingAt) : null
  };
}

function laneModel(watermarks, health, source) {
  const lanes = Array.isArray(watermarks?.data?.lanes) ? watermarks.data.lanes : [];
  const lastEvents = health?.available && health.data?.last_event_by_lane
    ? health.data.last_event_by_lane
    : {};
  return lanes.map(entry => {
    const [venue, market_type, symbol, channel] = String(entry?.lane_id ?? '').split('|');
    return {
      venue: venue || null,
      market_type: market_type || null,
      symbol: symbol || null,
      channel: channel || null,
      lane_id: entry?.lane_id ?? null,
      state: String(entry?.quality ?? 'UNKNOWN').toUpperCase(),
      observed_watermark: entry?.observed_watermark ?? null,
      landed_watermark: entry?.landed_watermark ?? null,
      last_event: lastEvents[entry?.lane_id] ?? null,
      source
    };
  });
}

function alertModel(currentRun, health, watermarks, healthSource, failedWorkers, capacityStateValue) {
  const alerts = [];
  const add = (severity, message, value = null) => alerts.push({ severity, message, value });
  if (!currentRun.available) add('CRITICAL', 'current-run.json is unavailable.');
  else if (currentRun.data?.status !== 'RUNNING') add('INFO', `F1 status is ${currentRun.data?.status ?? 'UNKNOWN'}.`);
  if (!health.available) add('WARNING', 'health.json is unavailable.');
  else if (health.data?.process_alive === false) add('CRITICAL', 'Runtime reports process_alive=false.');
  if (healthSource.state === 'STALE') add('WARNING', 'The live health snapshot is overdue.', healthSource.age_ms);
  if (failedWorkers > 0) add('CRITICAL', 'One or more workers failed.', failedWorkers);
  if (capacityStateValue === 'BACKLOG_GROWING') add('WARNING', 'The five-minute capacity trend shows backlog growth.');
  if (!watermarks.available) add('WARNING', 'watermarks.json is unavailable.');
  return alerts;
}

export async function buildDashboard(stateRoot, { now = Date.now(), history = createRollingHistory() } = {}) {
  const nowMs = typeof now === 'number' ? now : Date.parse(now);
  const [currentRun, health, watermarks] = await Promise.all([
    readJson(stateRoot, 'current-run.json'),
    readJson(stateRoot, 'health.json'),
    readJson(stateRoot, 'watermarks.json')
  ]);
  const currentRunSource = describeSource(currentRun, nowMs);
  const healthSource = describeSource(health, nowMs, HEALTH_GRACE);
  const watermarksSource = describeSource(watermarks, nowMs);
  const status = currentRun.available ? String(currentRun.data?.status ?? 'UNKNOWN').toUpperCase() : 'NO_ACTIVE_F1';
  const expectedEnd = Date.parse(currentRun.data?.expected_end);
  const active = status === 'RUNNING' && (!Number.isFinite(expectedEnd) || nowMs < expectedEnd);
  const pipeline = pipelineModel(health, healthSource);
  const runKey = currentRun.available ? currentRun.data?.collection_started_at ?? null : null;
  const capacity = rollingCapacity(history, health.available ? health.data : null, runKey, nowMs);

  return {
    schema_version: 'f1-runtime-dashboard-v1',
    captured_at: new Date(nowMs).toISOString(),
    run: {
      active,
      status,
      process_started_at: currentRun.data?.process_started_at ?? null,
      collection_started_at: currentRun.data?.collection_started_at ?? null,
      controlled_restart_at: currentRun.data?.controlled_restart_at ?? null,
      expected_end: currentRun.data?.expected_end ?? null,
      process_uptime_ms: elapsed(currentRun.data?.process_started_at, nowMs),
      collection_elapsed_ms: elapsed(currentRun.data?.collection_started_at, nowMs),
      restart_remaining_ms: remaining(currentRun.data?.controlled_restart_at, nowMs),
      run_remaining_ms: remaining(currentRun.data?.expected_end, nowMs),
      health_snapshot_at: health.data?.timestamp ?? null,
      last_landing_time: health.data?.last_landing_time ?? null
    },
    pipeline,
    capacity,
    lanes: laneModel(watermarks, health, watermarksSource),
    alerts: alertModel(currentRun, health, watermarks, healthSource, pipeline.failed_workers.value, capacity.state),
    sources: {
      current_run: currentRunSource,
      health: healthSource,
      watermarks: watermarksSource
    }
  };
}

import { randomUUID } from 'node:crypto';

// Reuse Collector Health V1 unchanged inside a versioned transport envelope.
export const HEALTH_FIELDS = ['schema_version', 'collector_id', 'generated_at', 'service_state', 'run_id',
  'last_market_available_time', 'last_persisted_time', 'last_certified_time', 'last_published_time',
  'spool_depth', 'certification_debt', 'disk_free_bytes', 'clock_state', 'restart_count', 'overall_state',
  'last_market_observation_time', 'process_observed_at', 'snapshot_authority', 'heartbeat_reporting', 'required_lanes'];
export const STATES = ['HEALTHY', 'DEGRADED', 'STALE', 'COLLECTOR_DOWN', 'HOST_OR_NETWORK_OFFLINE', 'RECOVERED', 'UNKNOWN'];
export const MAX_BODY = 16384;
export const validId = value => typeof value === 'string' && /^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$/.test(value);
export function timestamp(value) {
  if (typeof value !== 'string' || !/^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,3})?(?:Z|[+-]\d\d:\d\d)$/.test(value)) throw new Error('INVALID_TIMESTAMP');
  const time = Date.parse(value);
  // Date.parse normalizes impossible calendar days; reject them explicitly.
  const [year, month, day] = value.slice(0, 10).split('-').map(Number);
  if (!Number.isFinite(time) || +value.slice(11, 13) > 23 || +value.slice(14, 16) > 59 || +value.slice(17, 19) > 59 ||
      month < 1 || month > 12 || day < 1 || day > new Date(Date.UTC(year, month, 0)).getUTCDate()) throw new Error('INVALID_TIMESTAMP');
  return time;
}
export function validateHealth(health) {
  if (!health || typeof health !== 'object' || Array.isArray(health) ||
      Object.keys(health).some(k => !HEALTH_FIELDS.includes(k)) || HEALTH_FIELDS.some(k => k !== 'required_lanes' && !(k in health))) throw new Error('INVALID_HEALTH_FIELDS');
  if (health.schema_version !== 'collector-health-v1' || health.snapshot_authority !== 'OBSERVABILITY_ONLY' || !validId(health.collector_id)) throw new Error('INVALID_HEALTH_CONTRACT');
  if (!['ONLINE', 'RUNNING', 'HEALTHY', 'STOPPED', 'DOWN', 'FAILED', 'UNKNOWN'].includes(health.service_state) ||
      !['HEALTHY', 'DEGRADED', 'STALE', 'UNKNOWN'].includes(health.overall_state) ||
      !['SYNCED', 'UNSYNCED', 'UNKNOWN'].includes(health.clock_state) ||
      !['NOT_CONFIGURED', 'ENABLED', 'DEGRADED'].includes(health.heartbeat_reporting)) throw new Error('INVALID_HEALTH_STATE');
  if (health.run_id !== null && (typeof health.run_id !== 'string' || health.run_id.length > 256 || /[\x00-\x1f]/.test(health.run_id))) throw new Error('INVALID_RUN_ID');
  for (const key of ['spool_depth', 'certification_debt', 'disk_free_bytes', 'restart_count']) {
    if (health[key] !== null && (!Number.isSafeInteger(health[key]) || health[key] < 0)) throw new Error('INVALID_COUNTER');
  }
  for (const key of ['generated_at', 'last_market_available_time', 'last_persisted_time', 'last_certified_time',
    'last_published_time', 'last_market_observation_time', 'process_observed_at']) {
    if (health[key] !== null || key === 'generated_at') timestamp(health[key]);
  }
  if (health.required_lanes != null) {
    if (!Array.isArray(health.required_lanes) || health.required_lanes.length > 48) throw new Error('INVALID_REQUIRED_LANES');
    for (const lane of health.required_lanes) {
      if (!lane || typeof lane.lane !== 'string' || !/^[a-zA-Z0-9_:|/-]{1,128}$/.test(lane.lane)
          || !['LIVE', 'RECOVERING', 'DOWN'].includes(lane.health)) throw new Error('INVALID_LANE_HEALTH');
      for (const key of ['recovery_duration_ms', 'down_duration_ms', 'last_fact_age_ms']) {
        if (key === 'last_fact_age_ms' && lane[key] === null) continue;
        if (!Number.isSafeInteger(lane[key]) || lane[key] < 0) throw new Error('INVALID_LANE_DURATION');
      }
    }
  }
  return health;
}
export function heartbeat(health, collectorId = health.collector_id, id = randomUUID()) {
  const projected = Object.fromEntries(HEALTH_FIELDS.map(k => [k, health[k] ?? null]));
  projected.collector_id = collectorId;
  return { schema_version: 'collector-heartbeat-v1', heartbeat_id: id, health: validateHealth(projected) };
}
export function validateHeartbeat(body, now, skewMs = 120000, maxAgeMs = 600000) {
  if (!body || Object.keys(body).sort().join(',') !== 'health,heartbeat_id,schema_version' ||
      body.schema_version !== 'collector-heartbeat-v1' || !validId(body.heartbeat_id)) throw new Error('INVALID_HEARTBEAT');
  validateHealth(body.health);
  const generated = timestamp(body.health.generated_at);
  if (generated > now + skewMs || generated < now - maxAgeMs) throw new Error('HEARTBEAT_CLOCK_SKEW');
  for (const [key, value] of Object.entries(body.health)) {
    if ((key.endsWith('_time') || key === 'process_observed_at') && value !== null && timestamp(value) > now + skewMs) throw new Error('HEALTH_CLOCK_SKEW');
  }
  if (Buffer.byteLength(JSON.stringify(body)) > MAX_BODY) throw new Error('BODY_LIMIT');
  return body;
}
export function positive(value, fallback, name, max = 86400000) {
  const number = value === undefined || value === '' ? fallback : Number(value);
  if (!Number.isSafeInteger(number) || number <= 0 || number > max) throw new Error(`INVALID_${name}`);
  return number;
}

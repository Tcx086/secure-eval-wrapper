import { requestJson, endpoint } from '../../monitoring/http.mjs';
import { STATES, timestamp } from '../../monitoring/contract.mjs';

const FIELDS = ['schema_version', 'snapshot_authority', 'collector_id', 'evaluated_at', 'state', 'reasons', 'last_seen',
  'heartbeat_age_ms', 'offline_since', 'last_recovery', 'last_reminder', 'last_alert_state', 'restart_observation',
  'service_state', 'run_id', 'last_market_available_time', 'last_market_observation_time', 'market_age_ms',
  'last_certified_time', 'certification_debt', 'disk_free_bytes', 'clock_state'];
export function createRemoteHealthReader({ url, token, collectorId = 'local-collector', now = Date.now, request = requestJson } = {}) {
  if (url) endpoint(url);
  let cached, cacheAt = -Infinity, pending;
  async function read() {
    if (!url) return { configured: 'NO', source: 'EXTERNAL OBSERVATION', availability: 'NOT_CONFIGURED', state: 'UNKNOWN' };
    if (cached && now() - cacheAt < 30000) return cached;
    if (pending) return pending;
    pending = (async () => {
      try {
        const result = await request(url, { token, connectMs: 1000, timeoutMs: 2000 });
        if (result.schema_version !== 'remote-collector-status-v1' || result.snapshot_authority !== 'EXTERNAL_OBSERVATION_ONLY' ||
            result.collector_id !== collectorId || !STATES.includes(result.state) ||
            Math.abs(now() - timestamp(result.evaluated_at)) > 120000 || JSON.stringify(result).length > 12000 ||
            !Array.isArray(result.reasons) || result.reasons.length > 16) throw new Error('INVALID_REMOTE_STATUS');
        if (result.reasons.some(reason => typeof reason !== 'string' || !/^[A-Z_]{1,80}$/.test(reason))) throw new Error('INVALID_REMOTE_REASONS');
        for (const key of ['last_seen', 'offline_since', 'last_recovery', 'last_reminder', 'restart_observation',
          'last_market_available_time', 'last_market_observation_time', 'last_certified_time']) if (result[key] !== null) timestamp(result[key]);
        for (const key of ['heartbeat_age_ms', 'market_age_ms', 'certification_debt', 'disk_free_bytes']) {
          if (result[key] !== null && (!Number.isSafeInteger(result[key]) || result[key] < 0)) throw new Error('INVALID_REMOTE_COUNTER');
        }
        for (const key of ['service_state', 'run_id', 'last_alert_state', 'clock_state']) {
          if (result[key] !== null && (typeof result[key] !== 'string' || result[key].length > 256)) throw new Error('INVALID_REMOTE_TEXT');
        }
        cached = { ...Object.fromEntries(FIELDS.map(key => [key, result[key] ?? null])),
          configured: 'YES', source: 'EXTERNAL OBSERVATION', availability: 'AVAILABLE' };
      } catch {
        cached = { configured: 'YES', source: 'EXTERNAL OBSERVATION', availability: 'UNAVAILABLE', state: 'UNKNOWN' };
      } finally { cacheAt = now(); pending = null; }
      return cached;
    })();
    return pending;
  }
  return { read };
}

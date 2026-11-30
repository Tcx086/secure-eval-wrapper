import { timestamp, validateHeartbeat, positive } from './contract.mjs';

export const DEFAULT_POLICY = { warningMs: 600000, offlineMs: 900000, reminderMs: 3600000,
  marketStaleMs: 600000, certificationStaleMs: 3600000, debtWarning: 1, diskWarningBytes: null,
  skewMs: 120000, maxHeartbeatAgeMs: 600000 };
const iso = time => new Date(time).toISOString();
const down = state => ['HOST_OR_NETWORK_OFFLINE', 'COLLECTOR_DOWN'].includes(state);
export class RemoteHealthEvaluator {
  constructor({ store, sink, now = Date.now, policy = {} }) {
    this.store = store; this.sink = sink; this.now = now; this.policy = { ...DEFAULT_POLICY, ...policy };
    for (const [key, value] of Object.entries(this.policy)) if (value !== null) positive(value, undefined, key, Number.MAX_SAFE_INTEGER);
    if (this.policy.offlineMs <= this.policy.warningMs) throw new Error('INVALID_OFFLINE_THRESHOLD');
    this.alertFailures = 0; this.alertDrops = 0; this.sinkBusy = false;
  }
  derive(record, now) {
    if (!record.heartbeat) return { state: 'UNKNOWN', reasons: ['NO_HEARTBEAT'] };
    const age = Math.max(0, now - timestamp(record.last_seen)), h = record.heartbeat.health, p = this.policy;
    if (age >= p.offlineMs) return { state: 'HOST_OR_NETWORK_OFFLINE', reasons: ['HEARTBEAT_MISSING'] };
    if (age >= p.warningMs) return { state: 'STALE', reasons: ['HEARTBEAT_LATE'] };
    if (['STOPPED', 'DOWN', 'FAILED'].includes(h.service_state)) return { state: 'COLLECTOR_DOWN', reasons: ['SERVICE_NOT_RUNNING'] };
    const reasons = [];
    if (h.required_lanes?.some(lane => lane.health === 'DOWN' && lane.down_duration_ms > 300_000)) reasons.push('REQUIRED_LANE_DOWN');
    if (h.last_market_available_time && now - timestamp(h.last_market_available_time) >= p.marketStaleMs) reasons.push('DATA_STALE');
    // Receive time stays distinct from available time, even when availability is unreported.
    if (h.last_market_observation_time && now - timestamp(h.last_market_observation_time) >= p.marketStaleMs) reasons.push('MARKET_OBSERVATION_STALE');
    if (h.certification_debt >= p.debtWarning || (h.last_certified_time && now - timestamp(h.last_certified_time) >= p.certificationStaleMs)) reasons.push('CERTIFICATION_STALE');
    if (p.diskWarningBytes !== null && h.disk_free_bytes !== null && h.disk_free_bytes < p.diskWarningBytes) reasons.push('DISK_LOW');
    if (h.clock_state === 'UNSYNCED') reasons.push('CLOCK_UNSYNCED');
    if (h.overall_state === 'DEGRADED' || h.overall_state === 'STALE') reasons.push('LOCAL_' + h.overall_state);
    if (h.heartbeat_reporting === 'DEGRADED') reasons.push('REPORTING_DEGRADED');
    if (reasons.length) return { state: 'DEGRADED', reasons };
    if (!['ONLINE', 'RUNNING', 'HEALTHY'].includes(h.service_state) || h.overall_state === 'UNKNOWN') return { state: 'UNKNOWN', reasons: ['INSUFFICIENT_LOCAL_EVIDENCE'] };
    return { state: 'HEALTHY', reasons: [] };
  }
  event(record, event, previous, now) {
    const h = record.heartbeat?.health;
    const item = { namespace: 'operational-monitoring-v1', collector_id: record.collector_id, event,
      previous_state: previous, new_state: record.state, occurred_at: iso(now), last_seen: record.last_seen,
      offline_duration: record.offline_since ? Math.max(0, now - timestamp(record.offline_since)) : null,
      last_known_run_id: h?.run_id ?? null, last_market_available_time: h?.last_market_available_time ?? null,
      last_certified_time: h?.last_certified_time ?? null, last_published_time: h?.last_published_time ?? null,
      summary: record.reasons.join(', ') || event };
    record.events.push(item);
    return item;
  }
  transition(record, derived, now, fresh = false) {
    const previous = record.state, notices = [];
    const laneFailed = derived.reasons.includes('REQUIRED_LANE_DOWN') && !record.reasons?.includes('REQUIRED_LANE_DOWN');
    record.reasons = derived.reasons;
    if (fresh && record.outage && ['HEALTHY', 'DEGRADED'].includes(derived.state) &&
        ['ONLINE', 'RUNNING', 'HEALTHY'].includes(record.heartbeat.health.service_state)) {
      record.state = 'RECOVERED'; record.last_recovery = iso(now);
      notices.push(this.event(record, 'RECOVERED', previous, now));
      record.offline_since = null; record.last_reminder = null; record.outage = false; record.last_alert_state = null;
    } else {
      record.state = !fresh && previous === 'RECOVERED' && ['HEALTHY', 'DEGRADED'].includes(derived.state) ? 'RECOVERED' : derived.state;
      if (down(record.state)) record.outage = true;
      if (record.state === 'HOST_OR_NETWORK_OFFLINE' && !record.offline_since) record.offline_since = iso(timestamp(record.last_seen) + this.policy.offlineMs);
      if ((record.state !== previous || laneFailed) && ['STALE', 'DEGRADED', 'COLLECTOR_DOWN', 'HOST_OR_NETWORK_OFFLINE'].includes(record.state)) {
        record.last_alert_state = record.state;
        notices.push(this.event(record, record.state === 'HOST_OR_NETWORK_OFFLINE' ? 'OFFLINE' : record.state, previous, now));
      } else if (record.state === 'HOST_OR_NETWORK_OFFLINE' && now - timestamp(record.last_reminder ?? record.offline_since) >= this.policy.reminderMs) {
        record.last_reminder = iso(now); notices.push(this.event(record, 'REMINDER', previous, now));
      }
      if (record.state === 'HEALTHY') record.last_alert_state = null;
    }
    return notices;
  }
  notify(events) {
    if (!this.sink || !events.length) return;
    // No unbounded alert queue. Slow sinks drop deliveries, events remain queryable.
    if (this.sinkBusy) { this.alertDrops += events.length; return; }
    this.sinkBusy = true;
    void (async () => {
      try { for (const event of events) await this.sink.send(event); }
      catch { this.alertFailures++; }
      finally { this.sinkBusy = false; }
    })();
  }
  evaluate(id, now = this.now()) {
    const record = this.store.get(id);
    if (!record) return null;
    const before = JSON.stringify(record);
    const notices = this.transition(record, this.derive(record, now), now);
    if (JSON.stringify(record) !== before) this.store.put(record);
    this.notify(notices);
    return this.status(record, now);
  }
  receive(body, now = this.now()) {
    validateHeartbeat(body, now, this.policy.skewMs, this.policy.maxHeartbeatAgeMs);
    const record = this.store.get(body.health.collector_id);
    if (!record) throw new Error('UNKNOWN_COLLECTOR');
    if (record.heartbeat_ids.includes(body.heartbeat_id)) return { accepted: false, reason: 'DUPLICATE' };
    if (record.heartbeat && timestamp(body.health.generated_at) <= timestamp(record.heartbeat.health.generated_at)) return { accepted: false, reason: 'OLDER_OR_EQUAL' };
    const notices = this.transition(record, this.derive(record, now), now);
    const old = record.heartbeat?.health;
    record.last_seen = iso(now); record.heartbeat = structuredClone(body); record.heartbeat_ids.push(body.heartbeat_id);
    notices.push(...this.transition(record, this.derive(record, now), now, true));
    if (old && ((old.run_id && body.health.run_id && old.run_id !== body.health.run_id) ||
        (old.restart_count !== null && body.health.restart_count !== null && old.restart_count !== body.health.restart_count))) {
      record.restart_observation = iso(now); this.event(record, 'COLLECTOR_RESTARTED', record.state, now);
    }
    this.event(record, 'HEARTBEAT_RECEIVED', record.state, now);
    this.store.put(record); this.notify(notices);
    return { accepted: true, status: this.status(record, now) };
  }
  status(record, now) {
    const h = record.heartbeat?.health;
    return { schema_version: 'remote-collector-status-v1', snapshot_authority: 'EXTERNAL_OBSERVATION_ONLY',
      collector_id: record.collector_id, evaluated_at: iso(now), state: record.state, reasons: record.reasons,
      last_seen: record.last_seen, heartbeat_age_ms: record.last_seen ? Math.max(0, now - timestamp(record.last_seen)) : null,
      offline_since: record.offline_since, last_recovery: record.last_recovery, last_reminder: record.last_reminder,
      last_alert_state: record.last_alert_state, restart_observation: record.restart_observation,
      service_state: h?.service_state ?? 'UNKNOWN', run_id: h?.run_id ?? null,
      last_market_available_time: h?.last_market_available_time ?? null, last_market_observation_time: h?.last_market_observation_time ?? null,
      market_age_ms: h?.last_market_available_time ? Math.max(0, now - timestamp(h.last_market_available_time)) : null,
      last_certified_time: h?.last_certified_time ?? null, certification_debt: h?.certification_debt ?? null,
      disk_free_bytes: h?.disk_free_bytes ?? null, clock_state: h?.clock_state ?? 'UNKNOWN' };
  }
}

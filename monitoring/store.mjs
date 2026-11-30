import { existsSync, readFileSync, statSync, openSync, writeFileSync, fsyncSync, closeSync, renameSync } from 'node:fs';
import { validId, validateHealth, timestamp, STATES } from './contract.mjs';

// HeartbeatStore interface: get(id), put(record), ids(). Single observer writer.
// ponytail: one bounded JSON document; use SQLite transactions for multiple writers.
export class HeartbeatStore {
  constructor({ file, collectorIds = ['local-collector'], eventLimit = 128 } = {}) {
    if (!collectorIds.length || collectorIds.length > 16 || collectorIds.some(id => !validId(id)) ||
        new Set(collectorIds).size !== collectorIds.length || !Number.isInteger(eventLimit) || eventLimit < 1 || eventLimit > 256) throw new Error('INVALID_STORE_CONFIGURATION');
    this.file = file; this.eventLimit = eventLimit; this.securityEvents = [];
    this.records = new Map(collectorIds.map(collector_id => [collector_id, { collector_id, last_seen: null, heartbeat: null,
      state: 'UNKNOWN', reasons: ['NO_HEARTBEAT'], offline_since: null, last_alert_state: null, last_recovery: null,
      last_reminder: null, restart_observation: null, outage: false, events: [], heartbeat_ids: [] }]));
    if (file && existsSync(file)) {
      if (statSync(file).size > 8 * 1024 * 1024) throw new Error('STORE_LIMIT');
      const saved = JSON.parse(readFileSync(file, 'utf8'));
      if (saved.schema_version !== 'remote-monitor-store-v1' || !Array.isArray(saved.records) || saved.records.length > 16) throw new Error('INVALID_STORE');
      if (!Array.isArray(saved.security_events)) throw new Error('INVALID_STORE');
      this.securityEvents = saved.security_events.slice(-128);
      for (const record of saved.records) if (this.records.has(record.collector_id)) {
        if (!STATES.includes(record.state) || !Array.isArray(record.reasons) || !Array.isArray(record.events) ||
            !Array.isArray(record.heartbeat_ids) || record.heartbeat_ids.some(id => !validId(id)) || typeof record.outage !== 'boolean') throw new Error('INVALID_STORE');
        for (const key of ['last_seen', 'offline_since', 'last_recovery', 'last_reminder', 'restart_observation']) if (record[key] !== null) timestamp(record[key]);
        if (record.heartbeat) {
          validateHealth(record.heartbeat.health);
          if (!record.last_seen || record.heartbeat.health.collector_id !== record.collector_id ||
              record.heartbeat.schema_version !== 'collector-heartbeat-v1' || !validId(record.heartbeat.heartbeat_id)) throw new Error('INVALID_STORE');
        } else if (record.last_seen !== null || record.state !== 'UNKNOWN') throw new Error('INVALID_STORE');
        record.events = record.events.slice(-eventLimit); record.heartbeat_ids = record.heartbeat_ids.slice(-128);
        this.records.set(record.collector_id, record);
      }
    }
  }
  ids() { return [...this.records.keys()]; }
  get(id) { return structuredClone(this.records.get(id) ?? null); }
  put(record) {
    if (!this.records.has(record.collector_id)) throw new Error('UNKNOWN_COLLECTOR');
    record = structuredClone(record);
    record.events = record.events.slice(-this.eventLimit); record.heartbeat_ids = record.heartbeat_ids.slice(-128);
    const next = new Map(this.records); next.set(record.collector_id, record);
    this.save(next, this.securityEvents);
    this.records = next;
  }
  audit(event) {
    const next = [...this.securityEvents, event].slice(-128);
    this.save(this.records, next); this.securityEvents = next;
  }
  save(records, securityEvents) {
    if (this.file) {
      const data = JSON.stringify({ schema_version: 'remote-monitor-store-v1', records: [...records.values()], security_events: securityEvents });
      if (Buffer.byteLength(data) > 8 * 1024 * 1024) throw new Error('STORE_LIMIT');
      const fd = openSync(`${this.file}.tmp`, 'w', 0o600);
      try { writeFileSync(fd, data); fsyncSync(fd); } finally { closeSync(fd); }
      renameSync(`${this.file}.tmp`, this.file);
    }
  }
}

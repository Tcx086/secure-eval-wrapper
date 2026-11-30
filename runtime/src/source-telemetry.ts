import { LaneHealth } from './lane-health.js';
import { atomicReplaceJson } from './fs-safe.js';
import { safeDiagnostic } from './diagnostics.js';
import type { FactualRecord } from './types.js';

type Lane = { venue: string; symbol: string; stream: string; received: number; persisted: number;
  last_received: string | null; last_persisted_record: string | null; last_durable_write: string | null;
  connection: string; reconnects: number | null; last_disconnect: string | null; last_recovery: string | null;
  last_transport_observed: string | null; expected_poll_interval_ms: number | null; last_poll_records: number | null;
  worker_state: string;
  last_poll_success: string | null; last_error: { at: string; scope: string; message: string } | null;
  last_poll_error: { at: string; scope: string; message: string } | null };

// One bounded operational snapshot; never part of factual or certification authority.
export class SourceTelemetry {
  readonly lanes: Lane[];
  write_failure: { at: string; message: string } | null = null;
  last_durable_write: string | null = null;
  telemetry_error: string | null = null;
  private readonly health = new Map<Lane, LaneHealth>();
  private publication: Promise<void> | null = null;
  private readonly pollRows = new Map<string, { snapshot: string; rows: number }>();
  readonly started_at: string;
  constructor(readonly runId: string, lanes: Array<Pick<Lane, 'venue' | 'symbol' | 'stream'> & { expected_poll_interval_ms?: number }>, readonly now = Date.now, readonly runtimeInstanceId?: string) {
    if (lanes.length > 32) throw new Error('source telemetry lane limit exceeded');
    this.started_at = new Date(now()).toISOString();
    this.lanes = lanes.map(l => ({ ...l, received: 0, persisted: 0, last_received: null, last_persisted_record: null,
      last_durable_write: null, connection: l.stream === 'MARKET_STATE' || l.stream === 'OPTION_STATE' ? 'NOT_APPLICABLE' : 'UNKNOWN',
      reconnects: l.stream === 'MARKET_STATE' || l.stream === 'OPTION_STATE' ? null : 0,
      last_transport_observed: null, expected_poll_interval_ms: l.expected_poll_interval_ms ?? null, last_poll_records: null, worker_state: 'STARTING',
      last_disconnect: null, last_recovery: null, last_poll_success: null, last_error: null, last_poll_error: null }));
  }
  private lane(record: FactualRecord) {
    const stream = record.schema_version === 'workstation-source-fact-v2' ? record.source_family.toUpperCase() : 'TRADE';
    return this.lanes.find(l => l.venue === record.venue && l.symbol === record.symbol && l.stream === stream);
  }
  receive(record: FactualRecord) {
    const lane = this.lane(record); if (!lane) return;
    lane.received++;
    if (!lane.last_received || Date.parse(record.received_time) > Date.parse(lane.last_received)) lane.last_received = record.received_time;
    if (record.source === 'rest' && 'snapshot_id' in record && record.snapshot_id) {
      const key = `${lane.venue}/${lane.symbol}/${lane.stream}`, previous = this.pollRows.get(key);
      this.pollRows.set(key, { snapshot: record.snapshot_id, rows: previous?.snapshot === record.snapshot_id ? previous.rows + 1 : 1 });
    }
    // A validated WebSocket fact is receive evidence even when stderr acknowledgments arrive later.
    if (record.source === 'websocket' && Date.parse(record.received_time) >= Date.parse(lane.last_transport_observed ?? '1970-01-01')) {
      lane.connection = 'CONNECTED'; lane.last_transport_observed = record.received_time;
    }
    if (record.source === 'websocket' && lane.connection === 'CONNECTED' && lane.last_disconnect
      && Date.parse(record.received_time) > Date.parse(lane.last_disconnect) && (!lane.last_recovery || Date.parse(lane.last_recovery) <= Date.parse(lane.last_disconnect))) lane.last_recovery = record.received_time;
  }
  pollComplete(venue: string, snapshot: string, at: string, reportedRows: number) {
    const lanes = this.lanes.filter(l => l.venue === venue && l.expected_poll_interval_ms !== null);
    const receivedRows = lanes.reduce((total, lane) => {
      const rows = this.pollRows.get(`${lane.venue}/${lane.symbol}/${lane.stream}`);
      return total + (rows?.snapshot === snapshot ? rows.rows : 0);
    }, 0);
    // Only ordered stdout completion reconciled with accepted records establishes an empty lane.
    if (!Number.isFinite(Date.parse(at)) || !Number.isSafeInteger(reportedRows) || reportedRows <= 0 || receivedRows !== reportedRows) return;
    for (const lane of lanes) {
      if (lane.last_poll_success && Date.parse(at) < Date.parse(lane.last_poll_success)) continue;
      const rows = this.pollRows.get(`${lane.venue}/${lane.symbol}/${lane.stream}`);
      lane.last_poll_success = at;
      lane.last_poll_records = rows?.snapshot === snapshot ? rows.rows : 0;
    }
  }
  landed(records: FactualRecord[]) {
    const at = new Date(this.now()).toISOString();
    this.last_durable_write = at;
    for (const record of records) {
      const lane = this.lane(record); if (!lane) continue;
      lane.persisted++; lane.last_durable_write = at;
      if (!lane.last_persisted_record || Date.parse(record.available_time) > Date.parse(lane.last_persisted_record)) lane.last_persisted_record = record.available_time;
    }
  }
  diagnostic(venue: string, event: Record<string, unknown>) {
    const at = String(event.utc ?? event.timestamp_utc ?? new Date(this.now()).toISOString());
    if (!Number.isFinite(Date.parse(at))) return;
    for (const lane of this.lanes.filter(l => l.venue === venue)) {
      if (event.event_type === 'PRODUCER_STARTED') lane.worker_state = 'RUNNING';
      if (event.event_type === 'PRODUCER_EXIT') lane.worker_state = event.exit_code === 0 && !event.transport_failure ? 'STOPPED' : 'FAILED';
      if (['WORKER_COVERAGE_LOST', 'WORKER_TERMINAL_FAILURE'].includes(String(event.event_type ?? event.type))) lane.worker_state = 'FAILED';
      const polling = lane.stream === 'MARKET_STATE' || lane.stream === 'OPTION_STATE' || lane.stream === 'OPTION_INSTRUMENT';
      if (event.event_type === 'SOURCE_ERROR') {
        const poll = Boolean(event.cycle_id);
        if (poll ? polling : lane.connection !== 'NOT_APPLICABLE') lane.last_error = { at, scope: poll ? 'POLL' : 'TRANSPORT_OR_SOURCE', message: String(safeDiagnostic(event.message ?? event.classification ?? 'Source error')).slice(0, 500) };
        if (poll && polling) lane.last_poll_error = lane.last_error;
      }
      if (lane.connection === 'NOT_APPLICABLE') continue;
      if (event.event_type === 'WS_RECONNECT_ATTEMPT' || event.event_type === 'WS_CONNECT_ATTEMPT' && Number(event.reconnect_attempt) > 0
        || event.event_type === 'PRODUCER_STARTED' && Number(event.attempt) > 1) lane.reconnects!++;
      if (Date.parse(at) < Date.parse(lane.last_transport_observed ?? '1970-01-01')) continue;
      if (event.event_type === 'PRODUCER_STARTED' || event.event_type === 'WS_CONNECT_ATTEMPT') { lane.connection = 'CONNECTING'; lane.last_transport_observed = at; }
      if (event.event_type === 'WS_OPEN' && venue === 'binance' || event.event_type === 'WS_SUBSCRIBE_ACK') {
        lane.connection = 'CONNECTED'; lane.last_transport_observed = at;
        if (lane.last_disconnect) lane.last_recovery = at;
      }
      if (event.event_type === 'WS_HEARTBEAT' && lane.connection === 'CONNECTED') lane.last_transport_observed = at;
      if (['WS_CLOSE', 'WS_ERROR', 'PRODUCER_EXIT'].includes(String(event.event_type))) {
        lane.connection = 'DISCONNECTED'; lane.last_disconnect = at; lane.last_transport_observed = at;
      }
      if (event.event_type === 'SOURCE_RECOVERY' && (!event.cycle_id || event.evidence === 'CURRENT_CONNECTION_ACK_AND_TRADES') && event.result === 'RECOVERED') { lane.connection = 'CONNECTED'; lane.last_recovery = at; lane.last_transport_observed = at; }
    }
  }
  snapshot(state: string, backlog: Record<string, number>) {
    return { schema_version: 'collector-source-telemetry-v1', run_id: this.runId, runtime_instance_id: this.runtimeInstanceId, started_at: this.started_at, observed_at: new Date(this.now()).toISOString(), state,
      lanes: this.lanes.map(l => {
        let health = this.health.get(l);
        if (!health) { health = new LaneHealth(Date.parse(this.started_at)); this.health.set(l, health); }
        const observed = Date.parse(l.expected_poll_interval_ms === null ? l.last_transport_observed ?? "" : l.last_poll_success ?? "");
        const live = l.worker_state === "RUNNING" && (l.expected_poll_interval_ms !== null || l.connection === "CONNECTED")
          && Number.isFinite(observed) && this.now() - observed < Math.max(60_000, (l.expected_poll_interval_ms ?? 0) * 2);
        return { ...l, ...health.snapshot(live, l.last_received === null ? null : Date.parse(l.last_received), this.now()) };
      }), ...backlog, last_durable_write: this.last_durable_write,
      write_failure: this.write_failure, telemetry_error: this.telemetry_error,
      count_basis: 'Accepted source records in this supervisor session; actual child received_time; persistence counted only after validated durable landing acknowledgment' };
  }
  publish(file: string, state: string, backlog: Record<string, number>, write: typeof atomicReplaceJson = atomicReplaceJson) {
    if (this.publication) return this.publication;
    this.publication = write(file, this.snapshot(state, backlog)).then(() => { this.telemetry_error = null; }, error => {
      this.telemetry_error = String(safeDiagnostic(String(error))).slice(0, 500);
    }).finally(() => { this.publication = null; });
    return this.publication;
  }
}

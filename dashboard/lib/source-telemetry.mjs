import { epoch, freshness } from './display.mjs';

const count = v => Number.isSafeInteger(v) && v >= 0;
export function validSourceSnapshot(native, run) {
  const clocks = ['last_received', 'last_persisted_record', 'last_durable_write', 'last_disconnect', 'last_recovery', 'last_poll_success', 'last_transport_observed'];
  return native?.schema_version === 'collector-source-telemetry-v1' && native.run_id === run
    && Number.isFinite(epoch(native.observed_at)) && ['RUNNING', 'DRAINING', 'STOPPED', 'FAILED'].includes(native.state)
    && ['started_at', 'last_durable_write'].every(k => native[k] == null || Number.isFinite(epoch(native[k])))
    && (native.runtime_instance_id == null || typeof native.runtime_instance_id === 'string' && native.runtime_instance_id.length <= 256)
    && ['queue_rows', 'queue_bytes', 'spool_rows', 'spool_bytes'].every(k => native[k] == null || count(native[k]))
    && (native.write_failure == null || Number.isFinite(epoch(native.write_failure.at)) && typeof native.write_failure.message === 'string')
    && Array.isArray(native.lanes) && native.lanes.length <= 32
    && native.lanes.every(l => l && ['received', 'persisted'].every(k => count(l[k]))
      && l.persisted <= l.received
      && (l.worker_state == null || ['STARTING', 'RUNNING', 'STOPPED', 'FAILED'].includes(l.worker_state))
      && ['venue', 'symbol', 'stream'].every(k => typeof l[k] === 'string' && l[k].length <= 128)
      && ['UNKNOWN', 'NOT_APPLICABLE', 'CONNECTING', 'CONNECTED', 'DISCONNECTED', 'FAILED'].includes(l.connection)
      && clocks.every(k => l[k] == null || Number.isFinite(epoch(l[k])))
      && ['reconnects', 'last_poll_records'].every(k => l[k] == null || count(l[k]))
      && (l.expected_poll_interval_ms == null || count(l.expected_poll_interval_ms) && l.expected_poll_interval_ms > 0)
      && ['last_error', 'last_poll_error'].every(k => l[k] == null || Number.isFinite(epoch(l[k].at)) && typeof l[k].message === 'string'))
    && new Set(native.lanes.map(l => `${l.venue}/${l.symbol}/${l.stream}`)).size === native.lanes.length;
}

// Operational projection only: source observations, landed records and certification stay independent.
export function createSourceTelemetry() {
  const samples = new Map();
  let run;
  return (model, contract, status, native, now) => {
    const nativeValid = validSourceSnapshot(native, model.run.run_id);
    const session = `${model.run.run_id}/${nativeValid ? native.runtime_instance_id ?? native.started_at ?? '' : ''}`;
    if (run !== session) { samples.clear(); run = session; }
    const nativeFresh = nativeValid && freshness(native.observed_at, now, 30000).state === 'FRESH';
    const products = model.v2_observation?.raw_landing?.products ?? [];
    const lanes = [...model.l2_lanes.map(l => ({ ...l, stream: 'L2' })), ...model.trade_lanes.map(l => ({ ...l, stream: 'TRADE' }))];
    for (const p of contract?.manifest?.products ?? []) {
      if (!p.required || !['deribit', 'hyperliquid'].includes(p.venue)) continue;
      lanes.push({ venue: p.venue, symbol: p.instrument, stream: p.product.toUpperCase(), cadence_ms: p.cadence_ms });
    }
    for (const p of products) if (!lanes.some(l => l.venue === p.venue && l.symbol === p.symbol && l.stream === p.product)) lanes.push({ ...p, stream: p.product });
    return lanes.map(l => {
      const id = `${l.venue}/${l.symbol}/${l.stream}`;
      const landed = products.find(p => p.venue === l.venue && p.symbol === l.symbol && p.product === l.stream);
      const producer = model.v2_observation?.producers.find(p => p.producer.startsWith(`${l.venue}-`) && p.producer.endsWith('-l2') === (l.stream === 'L2'));
      const n = nativeValid ? native.lanes.find(p => p.venue === l.venue && p.symbol === l.symbol && p.stream === l.stream) : null;
      const polling = ['OPTION_STATE', 'MARKET_STATE'].includes(l.stream);
      const mixed = l.stream === 'OPTION_INSTRUMENT';
      const received = n ? n.last_received ?? null : l.last_event ?? null;
      const interval = polling || mixed ? n?.expected_poll_interval_ms ?? l.cadence_ms ?? null : null;
      const threshold = polling || mixed ? interval == null ? 0 : interval * 2 + 30000 : 60000;
      const pollSuccess = n ? n.last_poll_success ?? null : producer?.last_poll_success ?? null;
      const source = freshness(polling || mixed ? pollSuccess : received, now, threshold,
        polling || mixed ? 'Successful complete polling cycle; instrument stream also has independent WebSocket lifecycle events' : received ? 'Actual producer receive timestamp' : 'Live receive timestamp not instrumented');
      const persisted = n?.persisted ?? landed?.persisted ?? l.persisted ?? null;
      const captured = n?.received ?? l.captured ?? null;
      const observedAt = l.stream === 'L2' ? status?.updated_at : n ? native.observed_at : null;
      const sampleTime = epoch(observedAt), prior = samples.get(id);
      const rate = key => prior && sampleTime > prior.at && Number.isSafeInteger(key === 'captured' ? captured : persisted)
        && Number.isSafeInteger(prior[key]) && (key === 'captured' ? captured : persisted) >= prior[key]
        ? ((key === 'captured' ? captured : persisted) - prior[key]) / ((sampleTime - prior.at) / 1000) : null;
      let rates = prior?.rates ?? { receive: null, persist: null };
      if (Number.isFinite(sampleTime) && sampleTime !== prior?.at) {
        rates = { receive: rate('captured'), persist: rate('persisted') };
        samples.set(id, { at: sampleTime, captured, persisted, rates });
      }
      const sampleFresh = freshness(observedAt, now, 30000).state === 'FRESH';
      const transport = freshness(n?.last_transport_observed, now, 30000, 'Verified source transport observation; not a data event');
      const receiveFreshness = freshness(received, now, 60000, 'Actual accepted source record receive time');
      const lastError = n ? n.last_error ?? null : producer?.last_error ?? null;
      const pollError = n ? n.last_poll_error ?? null : producer?.last_poll_error ?? (lastError?.scope === 'POLL' ? lastError : null);
      const pollFailed = (polling || mixed) && pollError && epoch(pollError.at) > epoch(pollSuccess ?? 0) && freshness(pollError.at, now, threshold).state === 'FRESH';
      const stopped = model.service_state === 'STOPPED' || model.run.completed || l.stream === 'L2' && status?.capture_state === 'CAPTURE_COMPLETE' || n && native.state === 'STOPPED' || nativeFresh && n?.worker_state === 'STOPPED';
      const liveObservation = observation => stopped ? { ...observation, observed_state: observation.state, state: 'STOPPED' } : observation;
      const optionalEvents = l.stream === 'OPTION_TRADE';
      const transportState = polling ? 'NOT_APPLICABLE' : l.stream === 'L2' ? sampleFresh ? l.state : 'STALE'
        : n ? nativeFresh ? n.connection : 'STALE' : 'UNKNOWN';
      const observationState = polling || mixed ? n?.last_poll_records === 0 ? 'NO_EVENT' : n?.last_poll_records > 0 ? 'OBSERVED' : 'UNKNOWN'
        : nativeFresh && optionalEvents && transportState === 'CONNECTED' && transport.state === 'FRESH' && receiveFreshness.state !== 'FRESH' ? 'NO_EVENT'
          : receiveFreshness.state === 'FRESH' ? 'OBSERVED' : receiveFreshness.state;
      const sinceConnection = !n?.last_disconnect || epoch(received) > epoch(n.last_disconnect);
      let state = 'UNKNOWN';
      if (stopped) state = 'STOPPED';
      else if (/FAIL|ABORT/.test(l.state ?? '') || n && nativeFresh && (n.worker_state === 'FAILED' || native.state === 'FAILED')) state = 'FAILED';
      else if (source.state === 'CLOCK_SKEW' || transport.state === 'CLOCK_SKEW') state = 'CLOCK_SKEW';
      else if (n && !nativeFresh || l.stream === 'L2' && !sampleFresh) state = 'STALE';
      else if (polling || mixed) state = pollFailed ? 'FAILED' : interval == null ? 'UNKNOWN' : source.state === 'FRESH' ? 'POLLING_OK' : source.state;
      else if (['DISCONNECTED', 'FAILED', 'CONNECTING'].includes(transportState)) state = transportState;
      else if (l.stream === 'L2' && l.state === 'LIVE' && source.state === 'FRESH') state = 'LIVE';
      else if (nativeFresh && transportState === 'CONNECTED' && (receiveFreshness.state === 'FRESH' && sinceConnection || optionalEvents && transport.state === 'FRESH')) state = 'LIVE';
      else if (source.state === 'STALE' || n && epoch(native.started_at) < now - 60000) state = 'STALE';
      else if (n && transportState === 'CONNECTED') state = 'AWAITING_DATA';
      return { ...l, id, mode: polling ? 'POLLING' : mixed ? 'POLLING_AND_EVENTS' : 'EVENT_STREAM', state,
        captured, persisted, last_event: received, source_freshness: liveObservation(source), receive_freshness: receiveFreshness,
        transport_state: transportState, transport_observation: transport, observation_state: observationState,
        expected_poll_interval_ms: interval, last_poll_records: polling || mixed ? n?.last_poll_records ?? null : null,
        count_scope: n ? 'SUPERVISOR_SESSION' : 'NATIVE_RUN_ARTIFACTS',
        polling_state: polling || mixed ? state === 'POLLING_OK' ? 'SUCCEEDED' : state : 'NOT_APPLICABLE',
        persistence_state: n && native.write_failure ? 'FAILED' : n && !nativeFresh ? 'STALE' : n ? 'REPORTED' : 'UNKNOWN',
        pending_records: nativeFresh && n ? Math.max(0, n.received - n.persisted) : null,
        write_failure: n ? native.write_failure ?? null : null,
        last_poll_success: polling || mixed ? pollSuccess : null,
        persisted_record: freshness(n ? n.last_persisted_record ?? null : landed?.last_available_time ?? (l.stream === 'L2' ? status?.lanes?.find(p=>p.venue===l.venue && p.symbol===l.symbol)?.last_persisted_record : null), now, Math.max(threshold, 360000), 'Last landed record available_time; not receive or durable-write time'),
        durable_write: liveObservation(freshness(n?.last_durable_write ?? (l.stream === 'L2' ? status?.lanes?.find(p=>p.venue===l.venue && p.symbol===l.symbol)?.last_persisted_time : null), now, l.stream === 'L2' ? 60000 : 360000, 'Producer acknowledgment after successful durable landing')),
        receive_rate: !stopped && sampleFresh ? rates.receive : null, persistence_rate: !stopped && sampleFresh ? rates.persist : null,
        rate_basis: 'Counter delta between distinct producer snapshots; no rates from receipt mtimes',
        reconnects: polling ? null : n ? n.reconnects ?? null : l.reconnects ?? null, last_disconnect: polling ? null : n ? n.last_disconnect ?? null : producer?.last_disconnect ?? null,
        last_recovery: polling ? null : n ? n.last_recovery ?? null : producer?.last_recovery ?? null, last_error: lastError, last_poll_error: pollError,
        evidence: l.stream === 'L2' ? 'Native L2 status; trust and sequence counters preserved' : n ? 'Native source telemetry snapshot' : 'Native landing receipts and bounded producer diagnostics',
        missing_reason: stopped ? 'Collector stopped; timestamps and counters are retained observations. Live rates are unavailable.' : n ? 'Receive counts are scoped to this supervisor session. Quiet optional streams require fresh transport evidence; NO_EVENT is not a guarantee against data loss.' : l.stream === 'L2' ? 'Durable-write and landed-record clocks require explicit native fields; counts and integrity remain independent.' : 'Current producer omits continuous receive/connection snapshots and durable-write timestamps. Persisted records never establish live connectivity.' };
    });
  };
}

export function telemetryCoverage(model) {
  const rows = model.source_lanes.flatMap(l => [
    ['connection', ['UNKNOWN', 'NOT_APPLICABLE'].includes(l.transport_state) ? null : l.transport_state, l.mode === 'POLLING' ? 'Not applicable' : 'Not currently instrumented', l.evidence],
    ['last_receive', l.last_event, 'Not currently instrumented', 'Producer actual receive timestamp'],
    ['received_count', l.captured, 'Not currently instrumented', l.stream === 'L2' ? 'Native normalized L2 fact count (not raw socket messages)' : 'Producer accepted source records'],
    ['persisted_count', l.persisted, 'Unobservable with current data', 'Native landing receipts / L2 status'],
    ['last_persisted_record', l.persisted_record.timestamp, 'Not currently instrumented', 'Native landing max_available_time'],
    ['last_durable_write', l.durable_write.timestamp, 'Not currently instrumented', 'Producer landing acknowledgment; never file mtime'],
    ['receive_rate', l.receive_rate, 'Unobservable with current data', l.rate_basis],
    ['persistence_rate', l.persistence_rate, 'Unobservable with current data', l.rate_basis],
    ['reconnect_count', l.reconnects, l.mode === 'POLLING' ? 'Not applicable' : 'Not currently instrumented', 'Cumulative producer transport counters'],
    ['last_disconnect', l.last_disconnect, l.mode === 'POLLING' ? 'Not applicable' : 'Unobservable with current data', 'Bounded diagnostic history; absence does not mean never'],
    ['last_recovery', l.last_recovery, l.mode === 'POLLING' ? 'Not applicable' : 'Unobservable with current data', 'Explicit source recovery diagnostic'],
    ['poll_success', l.last_poll_success, l.mode === 'EVENT_STREAM' ? 'Not applicable' : 'Unobservable with current data', 'POLL_COMPLETE; distinct from event-stream freshness'],
    ['poll_interval', l.expected_poll_interval_ms, l.mode === 'EVENT_STREAM' ? 'Not applicable' : 'Not currently instrumented', 'Configured producer cadence / run manifest'],
    ['poll_records', l.last_poll_records, l.mode === 'EVENT_STREAM' ? 'Not applicable' : 'Not currently instrumented', 'Validated completed snapshot; zero means no records for this lane in that poll'],
    ['pending_records', l.pending_records, 'Not currently instrumented', 'Accepted minus durably landed in the same supervisor session'],
    ['sequence_mismatches', l.sequence_mismatches, l.stream === 'L2' ? 'Not currently instrumented' : 'Not applicable', 'Native L2 integrity counter'],
  ].map(([field, value, missing, authority]) => ({ lane: l.id, field, classification: value == null ? missing : /rate/.test(field) ? 'Derivable from safe existing telemetry' : 'Available but not mapped', resolved: value != null, authority })));
  for (const [field, classification, authority] of [
    ['machine uptime / restarts / failed children / CPU / total host RAM / power / network / current clock', 'Not currently instrumented', 'Requires current host service/sensor sampler; static owner and preflight are historical'],
    ['throughput bytes / 5m / 1h totals; storage root footprints', 'Not currently instrumented', 'No bounded cumulative producer summaries; factual scans prohibited'],
    ['cold HDD / external heartbeat', 'Not applicable', 'Only when configured; external monitor is independent'],
    ['trade rejections / duplicate conflicts / gap / audit', 'Unobservable with current data', 'Native reports; absent is not zero'],
    ['compaction idle job metrics / terminal summary / publication', 'Unobservable with current data', 'Native artifact may not exist yet; no inferred completion'],
  ]) rows.push({ lane: 'Collector', field, classification, resolved: false, authority });
  for (const field of ['trade_queue_rows', 'trade_queue_bytes', 'trade_spool_rows', 'trade_spool_bytes', 'raw_pending_records', 'raw_writer_state']) {
    const value = model.persistence?.[field], resolved = value != null && !['UNKNOWN', 'STALE'].includes(value);
    rows.push({ lane: 'Collector', field, classification: resolved ? 'Available but not mapped' : 'Not currently instrumented', resolved,
      authority: 'Validated supervisor snapshot; stale gauges are unavailable, historical write failure remains visible' });
  }
  for (const field of ['total_bytes','used_bytes','available_bytes','utilization_percent','temperature_c','growth_24h_bytes']) {
    rows.push({ lane:'Storage', field, classification:model.storage?.[field] == null ? 'Unobservable with current data' : 'Available',
      resolved:model.storage?.[field] != null, authority:field === 'growth_24h_bytes' ? model.storage.growth_reason : 'Verified hot filesystem or matching independent sensor observation' });
  }
  return { authority: 'OBSERVABILITY_ONLY', classification_note: 'Available but not mapped identifies the original gap; resolved=true means mapped by this release.', fields: rows };
}

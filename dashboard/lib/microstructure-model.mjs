import { createV2Inputs } from './v2-inputs.mjs';
import { describeSource } from './freshness.mjs';
import { createArtifactReader, findLatestRun } from './microstructure-readers.mjs';

export const LANES = ['binance', 'okx', 'bybit'].flatMap(venue => ['BTCUSDT', 'ETHUSDT'].map(symbol => ({ venue, symbol })));
const pick = (value, names) => Object.fromEntries(names.map(name => [name, value?.[name] ?? null]));
const time = value => value == null ? NaN : typeof value === 'number' ? value : Date.parse(value);
const bad = value => ['FAIL', 'FAILED', 'CAPTURE_ABORTED'].includes(value);
const boundedLanes = lanes => (Array.isArray(lanes) ? lanes : []).slice(0, 6).map(lane => ({
  ...pick(lane, ['venue', 'symbol', 'normalized_facts', 'persisted_facts', 'sequence_mismatches', 'final_trust_state', 'source_coverage', 'latency', 'reconnects', 'last_event', 'slow_path_classification']),
  tail_latency_top_k: (Array.isArray(lane.tail_latency_top_k) ? lane.tail_latency_top_k : []).slice(0, 8).map(row => pick(row, ['trusted_view_latency_ms', 'received_time', 'compactor_active', 'gc_pause_ms']))
}));

function compactReport(report) {
  const l2 = report.l2 ?? {}, compaction = l2.compaction ?? {};
  return { ...pick(report, ['run_id', 'commit_sha', 'end', 'result', 'capture_result', 'maintenance_result', 'observability_result', 'readiness_result', 'readiness_blockers', 'actual_duration', 'telemetry_error', 'source_changed_during_soak']),
    trades: { ...pick(report.trades, ['capture_state', 'capture_result', 'capture_error', 'capture_failed_at', 'terminal_reason']), normalization_rejections: report.trades?.normalization_rejections ?? null, lanes: Object.fromEntries(LANES.map(({ venue, symbol }) => { const key = `${venue}|perp|${symbol}|TRADE`; return [key, pick(report.trades?.lanes?.[key], ['captured', 'persisted', 'last_received', 'max_interarrival_ms', 'reconnects'])]; })), final_spool: report.trades?.final_spool, audit: pick(report.trades?.audit, ['result', 'rows', 'duplicate_native_identities', 'invalid_files', 'decimal_exactness_gap', 'duplicate_policy']) },
    l2: { ...pick(l2, ['transport', 'normalization_rejections', 'result', 'capture_result', 'maintenance_result', 'observability_result', 'readiness_result', 'replay_result', 'error', 'writer', 'node_memory', 'compaction_health']), compaction_process: pick(l2.compaction_process, ['duration_ms', 'started_at', 'ended_at', 'error']), lanes: boundedLanes(l2.lanes),
      compaction: pick(compaction, ['index', 'compactions', 'input_rows', 'output_rows', 'metrics', 'spill_bytes', 'maintenance_quiescent', 'obsolete_committed_source_parts', 'current_bucket', 'temp_remnants', 'runtime_ms']) } };
}

export function createMicrostructureModel({ stateRoot, runRoot, now = Date.now } = {}) {
  const reader = createArtifactReader();
  const readV2 = createV2Inputs(reader);
  let selected = runRoot, discoveryAt = -Infinity;
  function build() {
    const clock = now();
    if (!runRoot && clock - discoveryAt >= 30_000) { selected = findLatestRun(stateRoot); discoveryAt = clock; }
    const root = selected;
    const read = (name, options) => root ? reader.read(root, name, options) : { available: false, data: null, error: 'NO_RUN_SELECTED' };
    const artifacts = {
      contract: read('run-contract.json'), status: read('l2/status.json'), telemetry: read('telemetry.jsonl', { tail: true }),
      summary: read('five-minute-summaries.jsonl', { tail: true }), report: read('combined-report.json', { limit: 16 * 1024 * 1024, project: compactReport }),
      index: read('active-index-status.json'), diagnostic: read('trade-source-diagnostics.jsonl', { tail: true })
    };
    const v2 = readV2(root, clock);
    if (v2) {
      artifacts.contract = v2.contract; artifacts.status = v2.status; artifacts.telemetry = v2.telemetry;
      if (v2.report) artifacts.report = v2.report;
    }
    const configuredLanes = v2?.lanes ?? LANES;
    const contract = artifacts.contract.data ?? {}, telemetry = artifacts.telemetry.data ?? artifacts.summary.data ?? {};
    const final = artifacts.report.data, completed = Boolean(final?.end);
    const status = artifacts.status.data ?? telemetry.l2 ?? {};
    const finalizing = status.maintenance_state === 'FINALIZING';
    const l2 = final?.l2 ?? status;
    const trade = { ...telemetry.trades, ...final?.trades };
    const sources = Object.fromEntries(Object.entries(artifacts).map(([name, source]) => [name, describeSource({ ...source,
      data: { timestamp: source.data?.updated_at ?? (typeof source.data?.at === 'string' ? source.data.at : null) ?? source.data?.end ?? source.data?.start } }, clock,
    completed || ['contract', 'report'].includes(name) ? Infinity : name === 'summary' ? 360_000 : 30_000)]));
    const l2Failed = bad(status.capture_result) || bad(status.capture_state);
    const tradeFailed = bad(trade.capture_result) || bad(trade.capture_state);
    const tradesRunning = !tradeFailed && trade.capture_state !== 'COMPLETED' && sources.telemetry.state === 'AVAILABLE'
      && Object.values(trade.lanes ?? {}).some(lane => Number.isFinite(time(lane.last_received)) && clock - time(lane.last_received) < 60_000);
    const l2Running = !l2Failed && status.capture_state !== 'CAPTURE_COMPLETE' && sources.status.state === 'AVAILABLE';
    const start = time(contract.start), end = time(final?.end);
    const elapsed = Number.isFinite(start) ? Math.max(0, (completed && Number.isFinite(end) ? end : clock) - start) : null;
    const run = { run_id: contract.run_id ?? final?.run_id ?? null, commit: contract.commit_sha ?? final?.commit_sha ?? null,
      status: completed ? bad(final.result) || bad(final.readiness_result) ? 'FAILED' : 'COMPLETED'
        : l2Failed ? tradesRunning ? 'CAPTURE_FAILED_TRADES_RUNNING' : 'CAPTURE_FAILED'
          : tradeFailed ? l2Running ? 'TRADE_CAPTURE_FAILED_L2_RUNNING' : 'CAPTURE_FAILED'
            : !artifacts.contract.available ? 'UNAVAILABLE' : sources.telemetry.state === 'AVAILABLE' ? 'RUNNING' : 'STALE',
      start: contract.start ?? null, requested_duration_ms: contract.requested_duration ?? null, elapsed_ms: elapsed,
      remaining_ms: completed ? 0 : elapsed == null || contract.requested_duration == null ? null : Math.max(0, contract.requested_duration - elapsed),
      capture_state: status.capture_state ?? null, capture_error: status.capture_error ?? trade.capture_error ?? null, capture_failed_at: status.capture_failed_at ?? trade.capture_failed_at ?? null,
      trade_capture_state: trade.capture_state ?? null, trade_terminal_reason: trade.terminal_reason ?? null,
      capture_result: final?.capture_result ?? (l2Failed || tradeFailed ? 'FAIL' : l2.capture_result ?? null), maintenance_result: final?.maintenance_result ?? l2.maintenance_result ?? null,
      observability_result: final?.observability_result ?? l2.observability_result ?? status.observability_result ?? null,
      readiness_result: final?.readiness_result ?? final?.result ?? null, completed };
    if (!completed && finalizing && !l2Failed && !tradeFailed) run.status = 'FINALIZING';
    const comp = l2.compaction ?? status.compaction ?? {}, index = status.active_index ?? artifacts.index.data ?? comp.index ?? {};
    const l2Lanes = configuredLanes.map(({ venue, symbol }) => {
      const lane = (Array.isArray(l2.lanes) ? l2.lanes : []).find(item => item?.venue === venue && item?.symbol === symbol) ?? {};
      const last = lane.source_coverage?.last_received_frame_time ?? lane.last_event ?? null;
      return { venue, symbol, captured: lane.normalized_facts ?? null, persisted: lane.persisted_facts ?? null,
        state: lane.trust_state ?? lane.final_trust_state ?? lane.state ?? 'UNKNOWN', last_event: last,
        source_gap_ms: lane.source_coverage?.longest_source_gap_ms ?? lane.source_gap_ms ?? null,
        sequence_mismatches: lane.sequence_mismatches ?? null, reconnects: (l2.transport ?? status.transport)?.[venue]?.reconnect_attempts ?? lane.reconnects ?? null,
        transport_scope: 'venue socket (shared by symbols)', transport: (l2.transport ?? status.transport)?.[venue] ?? null,
        stale: !completed && status.capture_state !== 'CAPTURE_COMPLETE' && Number.isFinite(time(last)) && clock - time(last) > 30_000,
        latency: lane.latency?.trusted_view_ms ?? null, slow_path: lane.slow_path_classification ?? null,
        top_k: (Array.isArray(lane.tail_latency_top_k) ? lane.tail_latency_top_k : []).slice(0, 8) };
    });
    const tradeLanes = configuredLanes.map(({ venue, symbol }) => {
      const lane = trade.lanes?.[`${venue}|perp|${symbol}|TRADE`];
      const stale = !completed && !tradeFailed && Number.isFinite(time(lane?.last_received)) && clock - time(lane.last_received) > 60_000;
      const known = lane?.captured != null || lane?.persisted != null || lane?.last_received != null;
      return { venue, symbol, captured: lane?.captured ?? null, persisted: lane?.persisted ?? null, state: tradeFailed ? 'CAPTURE_ABORTED' : !known ? 'UNKNOWN' : completed ? 'STOPPED' : stale ? 'STALE' : 'OBSERVED',
        last_event: lane?.last_received ?? null, source_gap_ms: lane?.max_interarrival_ms ?? null, sequence_mismatches: null, reconnects: lane?.reconnects ?? null, stale };
    });
    const alerts = [];
    const alert = (severity, code, message) => alerts.push({ severity, code, message });
    if (status.normalization_rejections > 0 || l2.normalization_rejections > 0 || trade.normalization_rejections > 0 || final?.readiness_blockers?.includes('SOURCE_NORMALIZATION_REJECTIONS')) alert('CRITICAL', 'SOURCE_NORMALIZATION_REJECTIONS', 'Source events were rejected before normalization.');
    if (final?.readiness_blockers?.includes('INVALID_NORMALIZATION_COUNTERS')) alert('CRITICAL', 'INVALID_NORMALIZATION_COUNTERS', 'Normalization counters are missing or invalid.');
    if (tradeFailed) alert('CRITICAL', 'TRADE_CAPTURE_FAILED', String(trade.capture_error ?? trade.terminal_reason ?? 'Trade capture failed.').slice(0, 1000));
    if (bad(run.capture_result)) alert('CRITICAL', 'CAPTURE_FAILED', 'Capture failed.');
    else if (bad(run.readiness_result)) alert('CRITICAL', 'READINESS_FAILED', 'Run readiness failed; inspect the separate capture and maintenance results.');
    if (bad(run.observability_result)) alert('CRITICAL', 'OBSERVABILITY_FAILED', 'The run recorded an observer freshness or maintenance failure, even if observation later recovered.');
    if (bad(status.landing_health) || status.writer_state === 'FAILED') alert('CRITICAL', 'PERSISTENCE_FAILED', 'Landing or persistence failed.');
    if (bad(final?.trades?.audit?.result)) alert('CRITICAL', 'IDENTITY_FAILED', 'Trade identity audit failed.');
    if (final?.source_changed_during_soak) alert('CRITICAL', 'SOURCE_IDENTITY_CHANGED', 'Source identity changed during capture.');
    if (bad(status.replay_result) || bad(l2.replay_result)) alert('CRITICAL', 'REPLAY_FAILED', 'Replay validation failed.');
    for (const lane of l2Lanes) {
      if (lane.sequence_mismatches > 0) alert('CRITICAL', 'SEQUENCE_MISMATCH', `${lane.venue} ${lane.symbol}: sequence mismatch.`);
      if (lane.stale) alert('WARNING', 'L2_STALE', `${lane.venue} ${lane.symbol}: L2 source is stale.`);
      if (!completed && /RECONNECT|RESYNC|BOOTSTRAP/.test(lane.state)) alert('WARNING', 'RECONNECT_ACTIVE', `${lane.venue} ${lane.symbol}: ${lane.state}.`);
    }
    for (const lane of tradeLanes) if (lane.stale) alert('WARNING', 'TRADE_STALE', `${lane.venue} ${lane.symbol}: trade silence; this does not prove data loss.`);
    if (status.oldest_spool_age_ms > 30_000 || trade.max_spool_age_ms > 30_000 || status.backpressure === 'DEGRADED') alert('WARNING', 'SPOOL_BACKLOG', 'Persistence backlog requires attention.');
    if (['FAILED', 'DEGRADED'].includes(status.compaction_health ?? l2.compaction_health)) alert('WARNING', 'COMPACTOR_DEGRADED', 'Compaction maintenance is degraded.');
    if (index.index_degraded || ['DEGRADED', 'FAILED'].includes(index.health) || index.reconciliation_required) alert('WARNING', 'INDEX_DEGRADED', 'Derived active index requires reconciliation or recovery.');
    if (index.index_mode === 'COLD_REBUILD') alert('WARNING', 'INDEX_REBUILDING', 'Derived active index recovery is in progress.');
    const indexAge = Number.isFinite(time(index.observed_at)) ? Math.max(0, clock - time(index.observed_at)) : null;
    const deferred = index.freshness === 'DEFERRED_BY_MAINTENANCE' && status.compaction_active && status.compaction_health !== 'FAILED' && sources.status.state === 'AVAILABLE';
    const freshness = index.freshness === 'DEFERRED_BY_MAINTENANCE' && !deferred ? 'FAILED' : index.freshness;
    const indexStale = !completed && !deferred && (freshness ? ['STALE_WHILE_IDLE', 'FAILED'].includes(freshness) : indexAge != null && indexAge > 150_000);
    if (deferred) alert('INFO', 'DEFERRED_BY_MAINTENANCE', 'Index observation is deferred by bounded maintenance; raw age remains visible.');
    if (indexStale) alert('WARNING', 'INDEX_STALE', 'Derived index observation is stale.');
    if (status.disk_free_bytes != null && status.disk_free_bytes < 5 * 1024 ** 3) alert('WARNING', 'DISK_LOW', 'Disk free space is below 5 GiB.');
    if (!artifacts.contract.available || (!completed && (sources.telemetry.state !== 'AVAILABLE' || sources.status.state !== 'AVAILABLE'))) alert('WARNING', 'SOURCE_UNAVAILABLE_OR_STALE', 'Observability source is missing or stale; current capture state is not confirmed.');
    if (contract.trade_decimal_exactness_gap) alert('INFO', 'DECIMAL_EXACTNESS_GAP', 'Trade decimal exactness gap remains recorded.');
    if (completed) alert('INFO', 'RUN_COMPLETE', 'Run has ended; these are persisted results.');
    const diagnostic = artifacts.diagnostic.data ?? {};
    if (!completed && sources.diagnostic.state === 'AVAILABLE' && /RECONNECT/.test(diagnostic.event_type ?? '')) alert('WARNING', 'RECONNECT_ACTIVE', 'Trade source reconnect is active.');
    return { schema_version: 'microstructure-dashboard-v1', title: 'MICROSTRUCTURE DISCOVERY FACTORY', captured_at: new Date(clock).toISOString(), run_root: root ?? null,
      run, l2_lanes: l2Lanes, trade_lanes: tradeLanes, trade_audit: final?.trades?.audit ?? null, alerts, sources,
      normalization: { l2_rejections: l2.normalization_rejections ?? null, trade_rejections: trade.normalization_rejections ?? null },
      persistence: { ...pick(status, ['spool_rows', 'spool_bytes', 'oldest_spool_age_ms', 'writer_state', 'landing_rss_bytes', 'landing_ack_count', 'disk_free_bytes']),
        trade_queue_rows: trade.queue_rows ?? null, trade_queue_bytes: trade.queue_bytes ?? null, trade_spool_rows: trade.spool_rows ?? null, trade_spool_bytes: trade.spool_bytes ?? null },
      compaction: { state: status.compaction_active ? 'ACTIVE' : status.compaction_active === false ? 'IDLE' : 'UNKNOWN', current_bucket: comp.current_bucket ?? null,
        groups: comp.compactions ?? null, input_rows: comp.input_rows ?? null, output_rows: comp.output_rows ?? null,
        rss_bytes: comp.metrics?.rss_bytes ?? null, spill_bytes: comp.spill_bytes ?? null, last_runtime_ms: comp.runtime_ms ?? l2.compaction_process?.duration_ms ?? (Number.isFinite(time(l2.compaction_process?.ended_at) - time(l2.compaction_process?.started_at)) ? time(l2.compaction_process.ended_at) - time(l2.compaction_process.started_at) : null),
        last_error: status.compaction_error ?? l2.compaction_process?.error ?? null,
        finalizer_state: finalizing && !completed ? 'FINALIZING' : comp.maintenance_quiescent ? 'QUIESCENT' : run.maintenance_result ?? 'UNKNOWN', obsolete_source_backlog: comp.obsolete_committed_source_parts ?? null, temp_remnants: comp.temp_remnants ?? null },
      active_index: { authority: 'DERIVED / REBUILDABLE', health: index.index_degraded ? 'DEGRADED' : index.health ?? 'UNKNOWN',
        lifecycle: deferred ? 'DEFERRED_BY_MAINTENANCE' : ['FAILED', 'STALE_WHILE_IDLE', 'POST_MAINTENANCE_GRACE'].includes(freshness) ? freshness : index.lifecycle ?? 'NOT_OBSERVED', freshness: freshness ?? null, observed_at: index.observed_at ?? null, age_ms: indexAge, stale: indexStale,
        skipped_busy: index.skipped_busy ?? 0, last_error: index.last_error ?? null, last_runtime_ms: index.last_runtime_ms ?? null,
        schema_version: index.schema_version ?? null, active_parts: index.active_part_count ?? null, landing_markers: index.indexed_landing_marker_count ?? null,
        compaction_markers: index.indexed_compaction_marker_count ?? null, file_bytes: index.index_file_bytes ?? null,
        last_incremental_update: index.last_incremental_update ?? null, last_reconcile: index.last_successful_reconcile_at ?? null, mode: index.index_mode ?? 'UNKNOWN' },
      memory: { driver_rss_bytes: telemetry.node_memory?.rss ?? status.node_memory?.rss ?? l2.node_memory?.rss ?? null,
        driver_heap_bytes: telemetry.node_memory?.heapUsed ?? status.node_memory?.heapUsed ?? null, landing_rss_bytes: status.landing_rss_bytes ?? l2.writer?.rss_bytes ?? null,
        arrow_live_bytes: status.landing_metrics?.arrow_bytes_allocated ?? l2.writer?.metrics?.arrow_bytes_allocated ?? null,
        compactor_rss_bytes: comp.metrics?.rss_bytes ?? null, index_rss_bytes: index.rss_bytes ?? null },
      source_health: { event: diagnostic.event_type ?? diagnostic.type ?? null, at: diagnostic.timestamp_utc ?? diagnostic.at ?? null,
        reason: String(diagnostic.previous_exit_reason ?? diagnostic.reason ?? '').slice(0, 240) || null },
      summary: { at: artifacts.summary.data?.at ?? null, elapsed_ms: artifacts.summary.data?.elapsed_ms ?? null },
      v2_observation: v2 ? { raw_landing: v2.raw, producers: v2.producers, readiness: v2.readiness, trade_live_counts: 'NOT_REPORTED; persisted counts update at native batch landing' } : null,
      read_only: true };
  }
  return { build, metrics: reader.metrics };
}

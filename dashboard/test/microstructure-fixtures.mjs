import { mkdirSync, writeFileSync } from 'node:fs';
import { join } from 'node:path';
import { LANES } from '../lib/microstructure-model.mjs';

export const NOW = Date.parse('2026-09-08T00:00:00Z');
export function writeFixture(root, scenario = 'healthy', now = NOW) {
  mkdirSync(join(root, 'l2'), { recursive: true });
  const write = (name, value) => writeFileSync(join(root, name), JSON.stringify(value));
  const contract = { run_id: `fixture-${scenario}`, commit_sha: 'a'.repeat(40), start: new Date(now - 60_000).toISOString(), requested_duration: 1_800_000, trade_decimal_exactness_gap: true };
  const index = { health: 'HEALTHY', schema_version: 1, index_mode: 'WARM_INCREMENTAL', active_part_count: 169, indexed_landing_marker_count: 128733, indexed_compaction_marker_count: 122,
    index_file_bytes: 100000, last_incremental_update: new Date(now).toISOString(), last_successful_reconcile_at: now / 1000 };
  const status = { updated_at: new Date(now).toISOString(), landing_health: 'HEALTHY', backpressure: 'HEALTHY', writer_state: 'READY', landing_rss_bytes: 100000000,
    landing_metrics: { arrow_bytes_allocated: 1000 }, landing_ack_count: 100, disk_free_bytes: 20 * 1024 ** 3, spool_rows: 0, spool_bytes: 0, oldest_spool_age_ms: 0,
    compaction_active: false, compaction_health: 'HEALTHY', compaction: { compactions: 2, input_rows: 1000, output_rows: 1000, metrics: { rss_bytes: 200000000 }, spill_bytes: 0, current_bucket: '2026-09-07T23:00:00Z', maintenance_quiescent: true, obsolete_committed_source_parts: 0, temp_remnants: 0, runtime_ms: 120 },
    lanes: LANES.map(lane => ({ ...lane, normalized_facts: 100, persisted_facts: 100, final_trust_state: 'LIVE', sequence_mismatches: 0, reconnects: 0,
      source_coverage: { last_received_frame_time: now - 100, longest_source_gap_ms: 200 }, latency: { trusted_view_ms: { p50: 1, p95: 2, p99: 3, p99_9: 4, max: 5 } }, tail_latency_top_k: [] })) };
  const telemetry = { at: new Date(now).toISOString(), elapsed_ms: 60000, node_memory: { rss: 90000000, heapUsed: 10000000 }, l2: status,
    trades: { lanes: Object.fromEntries(LANES.map(({ venue, symbol }) => [`${venue}|perp|${symbol}|TRADE`, { captured: 50, persisted: 50, last_received: new Date(now - 100).toISOString(), max_interarrival_ms: 1000 }])),
      queue_rows: 0, queue_bytes: 0, spool_rows: 0, spool_bytes: 0, max_spool_age_ms: 0 } };
  if (scenario === 'reconnect') { status.lanes[0].final_trust_state = 'RESYNC'; status.lanes[0].reconnects = 2; }
  if (scenario === 'trade-stale') telemetry.trades.lanes['bybit|perp|ETHUSDT|TRADE'].last_received = new Date(now - 120000).toISOString();
  if (scenario === 'spool-backlog') { status.oldest_spool_age_ms = 60000; status.spool_rows = 1000; status.spool_bytes = 200000; status.backpressure = 'DEGRADED'; }
  if (scenario === 'compactor-active') status.compaction_active = true;
  if (scenario === 'index-degraded') { index.health = 'DEGRADED'; index.index_degraded = true; }
  if (scenario === 'index-rebuilding') { index.health = 'RECOVERING'; index.index_mode = 'COLD_REBUILD'; }
  write('run-contract.json', contract); write('active-index-status.json', index);
  if (scenario !== 'missing-source') {
    write('l2/status.json', status);
    writeFileSync(join(root, 'telemetry.jsonl'), `${JSON.stringify(telemetry)}\n${scenario === 'partial-line' ? '{"at":' : ''}`);
    writeFileSync(join(root, 'five-minute-summaries.jsonl'), `${JSON.stringify(telemetry)}\n`);
  }
  if (['completed', 'failed'].includes(scenario)) write('combined-report.json', {
    end: new Date(now).toISOString(), result: scenario === 'failed' ? 'FAIL' : 'PASS', capture_result: scenario === 'failed' ? 'FAIL' : 'PASS', maintenance_result: 'PASS', readiness_result: scenario === 'failed' ? 'FAIL' : 'PASS', l2: status, trades: telemetry.trades
  });
  return { contract, status, telemetry, index, write };
}

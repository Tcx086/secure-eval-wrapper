import { mkdirSync, writeFileSync } from 'node:fs';
import { dirname, join } from 'node:path';
export const HOUR = 3600000;
export const START = Date.parse('2026-10-15T19:55:00Z');
export const NOW = Date.parse('2026-10-15T21:30:00Z');
export function hourlyFixture(root, hourCount = 4, products = 16) {
  const expected_segments = [], entries = [];
  for (let hour = 0; hour < hourCount; hour++) for (let lane = 0; lane < products; lane++) {
    const identity = { schema_version: 'exact-l2-frame-v1', run_id: 'hourly-fixture', venue: 'binance', product: 'perpetual_l2',
      instrument: `BTC${lane}`, capability: 'MBP_L2', source: 'binance-public', source_contract_version: '1',
      start_ms: Math.floor(START / HOUR) * HOUR + hour * HOUR, end_ms: Math.floor(START / HOUR) * HOUR + (hour + 1) * HOUR };
    expected_segments.push(identity);
    if (hour < 2) entries.push({ schema_version: 'v2-certification-state-v1', id: (hour * products + lane).toString(16).padStart(64, '0'),
      state: hour ? 'COMPLETED' : 'TERMINAL_UNCERTIFIED', updated_at: '2026-10-15T21:06:00Z',
      job: { identity }, ...(hour ? { certificate_hash: 'c'.repeat(64) } : { reason: 'binance:MBP_L2:PRODUCER_FAILED', first_failure: 'binance:MBP_L2:PRODUCER_FAILED' }) });
  }
  const contract = { schema_version: 'microstructure-v2-run-contract-v1', run_id: 'hourly-fixture', start_ms: START,
    end_ms: START + (hourCount - 1) * HOUR, expected_segments, manifest: { products: [] } };
  const write = (name, value) => { const path = join(root, name); mkdirSync(dirname(path), { recursive: true }); writeFileSync(path, JSON.stringify(value) + '\n'); };
  const save = () => {
    write('v2-run-contract.json', contract);
    for (const entry of entries) write(`certification-worker/states/${entry.id}.json`, entry);
    write('certification-worker/status.json', { schema_version: 'v2-certification-worker-status-v2', state: 'FAILED',
      failure: 'binance:MBP_L2:PRODUCER_FAILED', completed: entries.filter(e => e.state === 'COMPLETED').length,
      durable_failed: entries.filter(e => e.state === 'FAILED').length, terminal_uncertified: products,
      total_unresolved_debt: products, blocked_predecessor: 0, runnable_ready: 0, runnable_active: 0, as_of: new Date(NOW).toISOString() });
    write('l2-state/hourly-fixture/status.json', { at: NOW, updated_at: new Date(NOW).toISOString(), capture_state: 'RUNNING', capture_result: 'PENDING',
      lanes: [{ venue: 'binance', symbol: 'BTC0', trust_state: 'LIVE', last_event: NOW, normalized_facts: 123, persisted_facts: 120, sequence_mismatches: 0 }] });
  };
  save(); return { contract, entries, save, write };
}

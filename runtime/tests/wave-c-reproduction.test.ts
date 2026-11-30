import { mkdtemp, stat } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import path from 'node:path';
import { expect, it } from 'vitest';
import { L2ForensicRing } from '../src/l2-forensic-ring.js';
import { WatermarkManager } from '../src/watermarks.js';
import { trade } from './helpers.js';

it('P1-03 bounds resident evidence before an incident ends', async () => {
  const ring = new L2ForensicRing(await mkdtemp(path.join(tmpdir(), 'wave-c-repro-')), { incidentCapBytes: 4096 });
  const start = Date.parse('2026-09-10T00:00:00Z');
  for (let i = 0; i < 10_000; i++) {
    ring.trigger('SEQUENCE_MISMATCH', start + i * 1000);
    await ring.record({ at: start + i * 1000, venue: 'okx', cycle_id: 'c', raw: 'x'.repeat(500) });
  }
  const active = (ring as any).active;
  const records = active.records instanceof Map ? [...active.records.values()] : active.records;
  const bytes = active.bytes ?? Buffer.byteLength(records.map((r: unknown) => JSON.stringify(r)).join('\n'));
  console.log('P1-03', JSON.stringify({ records: records.length, bytes, reason_bytes: Buffer.byteLength(JSON.stringify(active.reason_counts ?? active.reason)) }));
  expect(bytes).toBeLessThanOrEqual(4096);
});

it('P1-05 normal watermark state does not retain historical identity strings', async () => {
  const file = path.join(await mkdtemp(path.join(tmpdir(), 'wave-c-watermark-')), 'watermarks.json');
  const manager = new WatermarkManager(file);
  manager.observe(trade('okx', 59));
  const heap = process.memoryUsage().heapUsed;
  const growth = [];
  for (let i = 0; i < 100_000; i++) {
    manager.observe({ ...trade('okx', 0), source_event_key: String(i) });
    if (i === 999 || i === 9999) {
      await manager.persist(); growth.push({ events: i + 1, bytes: (await stat(file)).size });
    }
  }
  const start = performance.now(); await manager.persist(); const persist = performance.now() - start;
  const restored = new WatermarkManager(file);
  const restoreStart = performance.now(); await restored.restore();
  const metrics = { late_events: 100_000, resident_identity_entries: (manager as any).lateEventIds?.size ?? 0,
    state_file_bytes: (await stat(file)).size, persist_ms: persist, restore_ms: performance.now() - restoreStart,
    heap_delta: process.memoryUsage().heapUsed - heap, unique_late_events: restored.all()[0]!.diagnostics.unique_late_events };
  console.log('P1-05', JSON.stringify(metrics));
  console.log('P1-05-growth', JSON.stringify([...growth, { events: 100000, bytes: metrics.state_file_bytes }]));
  expect(metrics.unique_late_events).toBe(100_000);
  expect(metrics.state_file_bytes).toBeLessThan(10_000);
});

import * as fs from 'node:fs/promises';
import { tmpdir } from 'node:os';
import path from 'node:path';
import { DatabaseSync } from 'node:sqlite';
import { afterEach, expect, it, vi } from 'vitest';
import * as safe from '../src/fs-safe.js';
import { semanticId } from '../src/identity.js';
import { WatermarkManager, laneId } from '../src/watermarks.js';
import { LateEventIndex, readWatermarkDocument } from '../src/late-event-index.js';
import { RecoveryManager } from '../src/recovery.js';
import { SpoolStore } from '../src/spool.js';
import { trade } from './helpers.js';

afterEach(() => vi.restoreAllMocks());
const file = async () => path.join(await fs.mkdtemp(path.join(tmpdir(), 'wave-c-late-')), 'watermarks.json');
const late = (i: number) => ({ ...trade('okx', 0), source_event_key: String(i) });
const identity = (i: number) => {
  const event = late(i);
  return semanticId('event-order-diagnostic', { lane_id: laneId(event), source_channel: event.source_channel,
    source_event_key: event.source_event_key, exchange_event_time: event.exchange_event_time, received_time: event.received_time });
};
const baselineStart = '2026-08-14T12:01:00.000Z', end = '2026-08-14T12:02:00.000Z';

it('same identity remains exact across windows, persist, restart and continued receives', async () => {
  const target = await file(), manager = new WatermarkManager(target);
  await manager.restore();
  manager.observe(trade('okx', 59)); manager.observe(late(1)); manager.observe(late(1));
  expect(manager.all()[0]!.diagnostics.unique_late_events).toBe(1);
  const regressions = manager.all()[0]!.diagnostics.watermark_regression_attempts;
  expect(regressions).toBe(4); // Observed + normalized regression on each call, including repeat identity.
  expect(manager.beginEvidenceWindow('wave-c', baselineStart)).toBe('ACTIVATED');
  const provenance = manager.evidenceWindowProvenance();
  manager.observe(late(1)); manager.observe(late(2));
  const before = manager.evidenceAt(end)[0]!;
  expect(before.evidence_window!.window_diagnostics.unique_late_events).toBe(1);
  expect(before.evidence_window!.window_diagnostics.watermark_regression_attempts).toBe(4);
  await manager.persist();
  const restored = new WatermarkManager(target); await restored.restore();
  expect(restored.beginEvidenceWindow('wave-c', baselineStart)).toBe('RESTORED');
  expect(restored.evidenceWindowProvenance()).toEqual(provenance);
  expect(restored.evidenceAt(end)).toEqual(manager.evidenceAt(end));
  restored.observe(late(2)); restored.observe(late(3));
  expect(restored.all()[0]!.diagnostics.unique_late_events).toBe(3);
  expect(restored.evidenceAt(end)[0]!.evidence_window!.window_diagnostics).toMatchObject({ unique_late_events: 2, watermark_regression_attempts: 8 });
  await restored.persist();
});

it('100000 IDs migrate from v4 through bounded streaming, retain exact membership and freeze provenance', async () => {
  const target = await file(), manager = new WatermarkManager(target);
  manager.observe(trade('okx', 59));
  manager.all()[0]!.diagnostics.unique_late_events = 100000;
  manager.beginEvidenceWindow('legacy-window', baselineStart);
  await manager.persist();
  const legacy = JSON.parse(await fs.readFile(target, 'utf8'));
  legacy.schema_version = 'watermarks-v4'; delete legacy.late_event_checkpoint;
  // Write the old producer's single-line array without allocating it in the migration implementation.
  const handle = await fs.open(target, 'w');
  await handle.write('{"diagnostic_event_ids":[');
  for (let i = 0; i < 100000; i++) await handle.write((i ? ',' : '') + JSON.stringify(identity(i)));
  await handle.write('],' + JSON.stringify(legacy).slice(1)); await handle.close();
  const restored = new WatermarkManager(target); const heap = process.memoryUsage().heapUsed, start = performance.now();
  await restored.restore();
  console.log('legacy-migration', JSON.stringify({ events: 100000, ms: performance.now() - start, heap_delta: process.memoryUsage().heapUsed - heap,
    state_file_bytes: (await fs.stat(target)).size, sqlite_bytes: (await fs.stat(`${target}.late-events.sqlite`)).size }));
  expect((await fs.stat(target)).size).toBeLessThan(10000);
  expect(restored.evidenceWindowProvenance()).toEqual(manager.evidenceWindowProvenance());
  restored.observe(late(0)); restored.observe(late(99999)); restored.observe(late(100000));
  expect(restored.all()[0]!.diagnostics.unique_late_events).toBe(100001);
  expect(restored.evidenceAt(end)[0]!.evidence_window!.window_diagnostics.unique_late_events).toBe(1);
  await restored.persist();
}, 30000);

it('failed JSON publication cannot make committed index IDs silently suppress post-restart counts', async () => {
  const target = await file(), manager = new WatermarkManager(target);
  manager.observe(trade('okx', 59)); manager.observe(late(1)); await manager.persist();
  manager.observe(late(2));
  vi.spyOn(safe, 'atomicReplaceJson').mockRejectedValueOnce(new Error('checkpoint write failed'));
  await expect(manager.persist()).rejects.toThrow('checkpoint write failed');
  const restored = new WatermarkManager(target); await restored.restore();
  expect(restored.all()[0]!.diagnostics.unique_late_events).toBe(1);
  restored.observe(late(1)); restored.observe(late(2));
  expect(restored.all()[0]!.diagnostics.unique_late_events).toBe(2); await restored.persist();
  await fs.unlink(`${target}.late-events.sqlite`);
  await expect(new WatermarkManager(target).restore()).rejects.toThrow('index is missing');
});

it('ordinary in-order traffic never opens an identity database; landing and recovery never re-observe', async () => {
  const target = await file(), manager = new WatermarkManager(target);
  const observed = vi.spyOn(manager, 'observe');
  manager.observe(trade('okx', 1)); manager.observe(trade('okx', 2)); await manager.persist();
  await expect(fs.stat(`${target}.late-events.sqlite`)).rejects.toMatchObject({ code: 'ENOENT' });
  const store = new SpoolStore(path.join(path.dirname(target), 'spool'), 4, 1000000);
  await store.finalize([trade('okx', 1)], 'wave-c', 'producer', 'runtime');
  const watermark = { [laneId(trade())]: { max_available_time: trade('okx', 1).available_time } };
  const landing = { land: async () => ({ watermarks_by_lane: watermark }) } as any;
  await new RecoveryManager(store).recover({ landing, jobId: 'recovery', watermarks: manager });
  manager.applyRawLanding(watermark, end);
  expect(observed).toHaveBeenCalledTimes(2);
  expect(manager.all()[0]!.diagnostics.unique_late_events).toBe(0);
});

it('failed legacy migration rolls back replacement membership and leaves the old checkpoint usable', async () => {
  const target = await file(), manager = new WatermarkManager(target);
  manager.observe(trade('okx', 59)); manager.observe(late(1)); await manager.persist();
  const original = await fs.readFile(target, 'utf8');
  await fs.writeFile(target, `{"diagnostic_event_ids":["${identity(2)}","bad"]}`);
  await expect(new WatermarkManager(target).restore()).rejects.toThrow('invalid legacy');
  await fs.writeFile(target, original);
  const restored = new WatermarkManager(target); await restored.restore(); restored.observe(late(1));
  expect(restored.all()[0]!.diagnostics.unique_late_events).toBe(1); await restored.persist();
});

it('SQLite cache bound, rollback, missing checkpoint and malformed legacy IDs fail explicitly', async () => {
  const target = await file(), index = new LateEventIndex(`${target}.sqlite`);
  expect(index.add(identity(1))).toBe(true); expect(index.add(identity(1))).toBe(false);
  const db = (index as any).database as DatabaseSync;
  expect(db.prepare('PRAGMA cache_size').get()!.cache_size).toBe(-256);
  expect(db.prepare('PRAGMA mmap_size').get()!.mmap_size).toBe(0);
  index.close(); index.restore(0); expect(index.add(identity(1))).toBe(true);
  index.checkpoint(); expect(() => index.restore(2)).toThrow('checkpoint is missing');
  for (const body of ['["bad"]', `["${identity(1)}",]`, `["${identity(1)}"`]) {
    await fs.writeFile(target, '{"diagnostic_event_ids":' + body + '}');
    await expect(readWatermarkDocument(target, () => {})).rejects.toThrow();
  }
});

import { testL2Config } from "./helpers.js";
import * as fs from 'node:fs/promises';
import { tmpdir } from 'node:os';
import path from 'node:path';
import { afterEach, expect, it, vi } from 'vitest';
import { FORENSIC_ENVELOPE_BYTES, L2ForensicRing } from '../src/l2-forensic-ring.js';
import { L2CaptureRun } from '../src/l2-capture.js';

vi.mock('node:fs/promises', async original => ({ ...await original<typeof fs>() }));
afterEach(() => vi.restoreAllMocks());
const start = Date.parse('2026-09-10T00:00:00Z');
const raw = (at: number, text = 'x'.repeat(500)) => ({ at, venue: 'okx', cycle_id: 'c1', raw: text });
const root = () => fs.mkdtemp(path.join(tmpdir(), 'wave-c-forensic-'));

it('F1-F4: six hours, 21600 triggers, byte-exact append accounting and bounded reasons before flush', async () => {
  const cap = 4096, ring = new L2ForensicRing(await root(), { incidentCapBytes: cap });
  const heap = process.memoryUsage().heapUsed;
  let maxRecords = 0, maxBytes = 0, maxReasons = 0, peakHeap = heap;
  await ring.record(raw(start - 1, 'before'));
  for (let i = 0; i < 21600; i++) {
    const at = start + i * 1000;
    ring.trigger(i % 2 ? 'RESYNC_FAILURE' : 'SEQUENCE_MISMATCH', at);
    await ring.record(raw(at, '"\\\n\u0000汉😀\ud800'.repeat(32)));
    const snapshot = ring.snapshot();
    expect(snapshot.active_encoded_bytes).toBeLessThanOrEqual(cap);
    expect(snapshot.ring_encoded_bytes).toBeLessThanOrEqual(cap);
    const active = (ring as any).active;
    expect([...active.records.values()].reduce((n: number, r: any) => n + Buffer.byteLength(r.data), 0)).toBe(snapshot.active_encoded_bytes);
    maxRecords = Math.max(maxRecords, snapshot.active_records); maxBytes = Math.max(maxBytes, snapshot.active_encoded_bytes);
    maxReasons = Math.max(maxReasons, snapshot.reason_state_bytes);
    if (i % 100 === 0) peakHeap = Math.max(peakHeap, process.memoryUsage().heapUsed);
  }
  expect(ring.snapshot().active_records_dropped).toBeGreaterThan(0);
  expect(ring.snapshot().active_bytes_dropped).toBeGreaterThan(0);
  const flushStart = performance.now(); const file = await ring.flushExpired(start + 21600 * 1000, true);
  const flushMs = performance.now() - flushStart;
  const text = await fs.readFile(file!, 'utf8'), lines = text.trim().split('\n').map(line => JSON.parse(line));
  expect(Buffer.byteLength(text)).toBeLessThanOrEqual(cap + FORENSIC_ENVELOPE_BYTES);
  expect(lines[0]).toMatchObject({ primary_reason: 'SEQUENCE_MISMATCH', reason_counts: { SEQUENCE_MISMATCH: 10800, RESYNC_FAILURE: 10800 }, truncated: true });
  expect(lines.at(-1).at).toBe(start + 21599 * 1000);
  console.log('F1-F4', JSON.stringify({ hours: 6, max_active_records: maxRecords, max_active_bytes: maxBytes, max_reason_bytes: maxReasons,
    artifact_bytes: Buffer.byteLength(text), records_dropped: lines[0].records_dropped, bytes_dropped: lines[0].bytes_dropped,
    flush_ms: flushMs, peak_heap_delta: peakHeap - heap }));
});

it('F8: oversized records and periodic specimens use the same bounds; INVALID vocabulary is finite', async () => {
  const ring = new L2ForensicRing(await root(), { incidentCapBytes: 1024, specimenIntervalMs: 1, specimenDurationMs: 10000 });
  await ring.record(raw(start));
  for (let i = 1; i < 2000; i++) {
    await ring.record(raw(start + i, i % 2 ? '汉'.repeat(10000) : 'small'));
    ring.trigger('INVALID_' + 'x'.repeat(i), start + i);
    expect(ring.snapshot().active_encoded_bytes).toBeLessThanOrEqual(1024);
    expect(ring.snapshot().reason_state_bytes).toBeLessThan(100);
  }
  const lines = (await fs.readFile((await ring.flushExpired(start + 2001, true))!, 'utf8')).trim().split('\n').map(line => JSON.parse(line));
  expect(lines[0]).toMatchObject({ primary_reason: 'PERIODIC_SPECIMEN', reason_counts: { PERIODIC_SPECIMEN: 1, INVALID_OTHER: 1999 }, truncated: true });
});

it.each(['daily', 'rolling', 'io'] as const)('F5-F7: %s failure remains visible while factual ingest continues', async kind => {
  const dir = await root(), config = await testL2Config(dir);
  const run = new L2CaptureRun({ ...config, storage: { minimum_free_bytes: 0 }, paths: { ...config.paths, state_root: dir, dataset_root: dir } }, 'test', ['okx'], ['BTCUSDT']) as any;
  const lane = [...run.lanes.values()][0] as any;
  lane.forensic = new L2ForensicRing(path.join(dir, 'evidence'), { incidentCapBytes: 1024,
    dailyCapBytes: kind === 'daily' ? 1 : 100000, rollingCapBytes: kind === 'rolling' ? 1 : 100000, postIncidentMs: 1 });
  if (kind === 'io') await fs.writeFile(lane.forensic.root, 'file blocks directory');
  await run.handle({ type: 'raw', venue: 'okx', symbol: 'BTCUSDT', receivedTime: start, cycleId: 'c1', raw: 'before' });
  await run.handle({ type: 'incident', venue: 'okx', symbol: 'BTCUSDT', at: start, reason: 'SEQUENCE_MISMATCH' });
  await run.handle({ type: 'raw', venue: 'okx', symbol: 'BTCUSDT', receivedTime: start + 2, cycleId: 'c1', raw: 'after' });
  // Real factual handler, with its own factual buffering independent of forensic raw retention.
  await run.handle({ type: 'fact', fact: { venue: 'okx', symbol: 'BTCUSDT', venueSymbol: 'BTC-USDT-SWAP', market: 'perpetual', source: 'websocket',
    eventType: 'snapshot', cycleId: 'c1', localFrameOrdinal: '1', exchangeEventTime: String(start + 3), receivedTime: String(start + 3),
    availableTime: String(start + 3), bids: [{ priceText: '99', sizeText: '1' }], asks: [{ priceText: '101', sizeText: '1' }], integrity: { sequenceId: '1' } },
    result: { applied: true, state: 'LIVE' }, view: null });
  expect(lane.counters.normalized_facts).toBe(1); expect(lane.records.length).toBeGreaterThan(0);
  expect(run.failure).toBeNull(); expect(run.unsafeDurability).toBe(false); expect(run.shutdownRequested).toBe(false);
  expect(run.report().capture_result).toBe('PASS');
  expect(run.report().lanes[0].forensic).toMatchObject({ health: 'DEGRADED', artifacts_dropped: 1,
    last_error_kind: kind === 'io' ? 'UNEXPECTED_FILESYSTEM_IO_FAILURE' : 'EXPECTED_FORENSIC_CAP_EXHAUSTION',
    [kind === 'io' ? 'io_failures' : `${kind}_cap_drops`]: 1 });
  await run.writeStatus();
  const status = JSON.parse(await fs.readFile(path.join(dir, 'test/status.json'), 'utf8'));
  expect(status.lanes[0].forensic.health).toBe('DEGRADED');
});

it('F6: rotates oldest artifacts within rolling cap and charges a long incident on its flush day', async () => {
  const dir = await root(), ring = new L2ForensicRing(dir, { incidentCapBytes: 1024, rollingCapBytes: 1000, dailyCapBytes: 100000 });
  for (let i = 0; i < 10; i++) {
    await ring.record(raw(start + i, 'context'));
    ring.trigger('CYCLE_MISMATCH', start + i);
    expect(await ring.flushExpired(start + 86400000 + i, true)).not.toBeNull();
    let bytes = 0;
    for (const name of await fs.readdir(dir)) { expect(name.startsWith('2026-09-11')).toBe(true); bytes += (await fs.stat(path.join(dir, name))).size; }
    expect(bytes).toBeLessThanOrEqual(1000);
  }
  expect(ring.snapshot().rolling_cap_rotations).toBeGreaterThan(0);
});

it('F7: partial write cleanup is owned, truthful and further writes are disabled after real IO failure', async () => {
  const dir = await root(), ring = new L2ForensicRing(dir);
  const open = fs.open;
  vi.spyOn(fs, 'open').mockImplementationOnce(async (name: any, flags: any) => {
    const handle = await open(name, flags);
    vi.spyOn(handle, 'writeFile').mockImplementationOnce(async () => { await handle.write('partial'); throw new Error('injected forensic IO'); });
    return handle;
  });
  ring.trigger('RESYNC_FAILURE', start); await ring.record(raw(start));
  expect(await ring.flushExpired(start, true)).toBeNull();
  expect(await fs.readdir(dir)).toEqual([]);
  ring.trigger('RESYNC_FAILURE', start + 1); await ring.flushExpired(start + 1, true);
  expect(ring.snapshot()).toMatchObject({ io_failures: 1, io_disabled_drops: 1, artifacts_dropped: 2, last_error: expect.stringContaining('injected forensic IO') });
});

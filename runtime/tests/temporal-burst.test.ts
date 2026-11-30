import assert from "node:assert/strict";
import { access, mkdir, mkdtemp, readFile, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import { setImmediate as yieldTurn, setTimeout as sleep } from "node:timers/promises";
import { afterEach, expect, it, vi } from "vitest";
import { BoundedEventQueue, DRAIN_TURN_ROWS } from "../src/queue.js";
import { canonicalJson } from "../src/identity.js";
import { Supervisor, type VenueWorkerResult } from "../src/supervisor.js";
import { L2CaptureRun } from "../src/l2-capture.js";
import type { LandingCoordinator, LandingOutput } from "../src/landing.js";
import type { SpoolBatch, SpoolBatchDocument } from "../src/spool.js";
import type { FactualRecord } from "../src/types.js";
import { temporalBurst } from "../scripts/benchmark-temporal-burst.js";
import { testL2Config, testConfig, trade } from "./helpers.js";

afterEach(() => vi.restoreAllMocks());

it("preserves FIFO, byte limits, wraparound, cutoff retention, and backpressure", async () => {
  const q = new BoundedEventQueue(8, 1_000_000, 0.75, 0.25);
  for (let cycle = 0; cycle < 20; cycle++) {
    const records = Array.from({ length: 8 }, (_, i) => trade("okx", cycle * 8 + i));
    records.forEach(row => q.enqueue(row));
    expect(q.depth).toBe(8); expect(q.isBackpressured).toBe(true);
    expect(() => q.enqueue(records[0]!)).toThrow("hard queue capacity");
    expect(q.drain(3, Number.MAX_SAFE_INTEGER)).toEqual(records.slice(0, 3));
    expect(await q.drainCooperatively(99, Number.MAX_SAFE_INTEGER)).toEqual(records.slice(3));
    expect(q.bytes).toBe(0); expect(q.isBackpressured).toBe(false);
    expect((q as any).items.filter(Boolean)).toHaveLength(0);
    expect((q as any).items.length).toBeLessThanOrEqual(8);
  }
  const rows = [trade("okx", 5), trade("okx", 1), trade("okx", 3), trade("okx", 2)];
  rows.forEach(row => q.enqueue(row));
  expect(q.countBefore(rows[2]!.available_time)).toBe(2);
  expect(q.countThrough(rows[2]!.available_time)).toBe(3);
  expect(q.drainBefore(rows[2]!.available_time, 1, 1)).toEqual([rows[1]]);
  expect(q.drainThrough(rows[2]!.available_time, 1, 1)).toEqual([rows[2]]);
  expect(q.drain(8, 1_000_000)).toEqual([rows[0], rows[3]]);
  expect(q.bytes).toBe(0);

  const batch = new BoundedEventQueue(5000, 10_000_000);
  const row = trade(), bytes = Buffer.byteLength(canonicalJson(row));
  for (let i = 0; i < 3000; i++) batch.enqueue(row);
  expect(await batch.drainCooperatively(3000, bytes * DRAIN_TURN_ROWS + bytes - 1)).toHaveLength(DRAIN_TURN_ROWS);
  expect(await batch.drainCooperatively(3000, 1)).toEqual([row]);
  expect(batch.bytes).toBe(batch.depth * bytes);
  let yielded = false;
  setImmediate(() => { yielded = true; batch.enqueue(row); });
  const oldDepth = batch.depth;
  expect(await batch.drainCooperatively(5000, 10_000_000)).toHaveLength(oldDepth);
  expect(yielded).toBe(true); expect(batch.depth).toBe(1);
  expect(batch.timing.max_drain_turn_rows).toBeLessThanOrEqual(DRAIN_TURN_ROWS);
});

it("150508 rows cannot block heartbeat for a second", async () => {
  const result = await temporalBurst();
  expect(result.pass).toBe(true);
  expect(result.timing!.max_drain_turn_rows).toBeLessThanOrEqual(DRAIN_TURN_ROWS);
  expect(result.heartbeat_ticks_during_drain).toBeGreaterThan(0);
}, 60_000);

it("12 lanes advance with a dominant trade burst through the real Supervisor, spool, and L2 ingest", async () => {
  const root = await mkdtemp(path.join(tmpdir(), "temporal-12-lanes-"));
  const config = testConfig(root);
  config.specialized_workers = [];
  config.queue = { max_events: 250_000, max_bytes: 268_435_456, pause_ratio: 0.75, resume_ratio: 0.35 };
  config.partition = { window_minutes: 15, max_rows: 50_000, max_bytes: 33_554_432 };
  config.spool.max_bytes = 536_870_912;
  await mkdir(config.paths.database_root, { recursive: true });
  const input: string[] = [], output: string[] = [], landed = new Set<string>();
  let activeLanding = 0, maxLanding = 0, inputBytes = 0;
  // Landing I/O is controlled, so ordering and ACK timing can be asserted; real
  // Parquet/identity/restart contracts are exercised by raw-capture-contract.test.
  const landing = { land: async (batch: SpoolBatch): Promise<LandingOutput> => {
    maxLanding = Math.max(maxLanding, ++activeLanding);
    const doc = JSON.parse(await readFile(batch.path, "utf8")) as SpoolBatchDocument;
    await sleep(10); await access(batch.path);
    output.push(...doc.records.map(row => row.source_event_key));
    landed.add(batch.batch_id); activeLanding--;
    return { schema_version: "raw-capture-landing-output-v1", spool_batch_id: batch.batch_id, spool_sha256: batch.sha256,
      rows_written: batch.rows, rows_by_lane: {}, watermarks_by_lane: {}, files: [] };
  } } as unknown as LandingCoordinator;
  const supervisor = new Supervisor(config, landing);
  const acknowledge = supervisor.spool.acknowledge.bind(supervisor.spool);
  vi.spyOn(supervisor.spool, "acknowledge").mockImplementation(async batch => {
    assert(landed.has(batch.batch_id), "ACK before successful landing");
    return acknowledge(batch);
  });
  let releaseFilled!: () => void, filledWorkers = 0;
  const filled = new Promise<void>(resolve => { releaseFilled = resolve; });
  const drain = supervisor.queue.drainCooperatively.bind(supervisor.queue);
  vi.spyOn(supervisor.queue, "drainCooperatively").mockImplementation(async (rows, bytes) => {
    await filled; // Deterministically reproduce the observed initial backlog.
    return drain(rows, bytes);
  });
  const venues = ["binance", "okx", "bybit"] as const, symbols = ["BTCUSDT", "ETHUSDT"] as const;
  const progress = new Map<string, { rows: number; callbacks: number; last: number; max_gap_ms: number }>();
  const advance = (key: string, rows: number) => {
    const now = performance.now(), lane = progress.get(key) ?? { rows: 0, callbacks: 0, last: now, max_gap_ms: 0 };
    lane.rows += rows; lane.callbacks++; lane.max_gap_ms = Math.max(lane.max_gap_ms, now - lane.last); lane.last = now;
    progress.set(key, lane);
  };
  vi.spyOn(supervisor as any, "runWorker").mockImplementation(async (...args: any[]) => {
    const worker = args[0] as VenueWorkerResult, emit = args[3] as (row: FactualRecord, at: number) => void;
    const count = worker.venue === "binance" ? 140_508 : 5000;
    const emitRow = (i: number) => {
      const row = trade(worker.venue, i, symbols[i % 2]);
      const at = new Date(Date.parse("2026-09-16T18:00:00Z") + i).toISOString();
      row.exchange_event_time = at; row.received_time = at; row.available_time = at;
      emit(row, performance.now()); worker.events++;
      input.push(row.source_event_key); inputBytes += Buffer.byteLength(canonicalJson(row));
    };
    const rounds = Math.ceil(140_508 / 256);
    for (let round = 0, i = 0; round < rounds; round++) {
      await yieldTurn();
      const start = i, end = Math.floor((round + 1) * count / rounds);
      while (i < end) emitRow(i++);
      advance(`${worker.venue}|${symbols[0]}|TRADE`, Math.ceil(end / 2) - Math.ceil(start / 2));
      advance(`${worker.venue}|${symbols[1]}|TRADE`, Math.floor(end / 2) - Math.floor(start / 2));
    }
    if (++filledWorkers === 3) releaseFilled();
    await filled;
    for (let round = 0; round < 64; round++) {
      await sleep(10);
      for (let i = 0; i < 2; i++) { emitRow(count + round * 2 + i); advance(`${worker.venue}|${symbols[i]}|TRADE`, 1); }
    }
    worker.connected = true; worker.terminal_state = "COMPLETED";
    worker.coverage = { requested_start: 0, requested_deadline: 1, result: "PASS", attempts: [] };
    return worker;
  });
  const l2Config = await testL2Config(root);
  l2Config.paths.state_root = root; l2Config.paths.dataset_root = root;
  const l2 = new L2CaptureRun(l2Config, "synthetic");
  let ticks = 0, last = performance.now(), maxLag = 0;
  const timer = setInterval(() => { const now = performance.now(); maxLag = Math.max(maxLag, now - last - 10); last = now; ticks++; }, 10);
  try {
    const l2Work = (async () => {
      await filled; // Keep all six L2 lanes active during drain/persistence, not only prefill.
      for (let round = 0; round < 256; round++) {
        await sleep(10);
        for (const venue of venues) for (const symbol of symbols) {
          const at = String(1_789_581_600_000 + round);
          await l2.ingest({ type: "fact", fact: { venue, symbol, venueSymbol: symbol, market: "perpetual", source: "websocket",
            eventType: round ? "delta" : "snapshot", cycleId: "burst", localFrameOrdinal: String(round + 1),
            exchangeEventTime: at, receivedTime: at, availableTime: at,
            bids: [{ priceText: "99", sizeText: "1" }], asks: [{ priceText: "101", sizeText: "1" }], integrity: { sequenceId: String(round + 1) } },
            result: { accepted: true, trustBefore: "LIVE", trustAfter: "LIVE" }, exact_available_latency_ms: 0, trusted_view_latency_ms: 0 });
          advance(`${venue}|${symbol}|L2`, 1);
        }
      }
    })();
    const result = await supervisor.runBounded("synthetic-burst", 10_000, 10_000, { acknowledge_after_landing: true, retain_records: false, retain_batch_history: false });
    await l2Work;
    expect(result.events).toBe(150_508 + 3 * 128); expect(result.bytes).toBe(inputBytes);
    expect(output).toEqual(input); expect(new Set(output).size).toBe(input.length);
    expect(maxLanding).toBe(1); expect(supervisor.pending.size).toBe(0);
    expect(await supervisor.spool.listFinalizedPending()).toEqual([]);
    expect(supervisor.queue.depth).toBe(0); expect(supervisor.queue.bytes).toBe(0);
    expect(result.max_queue_depth).toBeGreaterThanOrEqual(150_508);
    expect(result.max_queue_depth).toBeLessThanOrEqual(config.queue.max_events);
    expect(progress.size).toBe(12); expect(ticks).toBeGreaterThan(10); expect(maxLag).toBeLessThan(1000);
    for (const lane of progress.values()) { expect(lane.callbacks).toBeGreaterThan(60); expect(lane.max_gap_ms).toBeLessThan(1000); }
    expect((l2 as any).report().lanes.every((lane: { normalized_facts: number }) => lane.normalized_facts === 256)).toBe(true);
    expect(result.temporal_diagnostics!.max_drain_turn_rows).toBeLessThanOrEqual(DRAIN_TURN_ROWS);
    const evidence = { rows: input.length, output_rows: output.length, input_bytes: inputBytes, drops: 0, duplicates: 0, fifo: "IDENTICAL",
      max_concurrent_landing: maxLanding, queue_high_water: result.max_queue_depth, heartbeat_ticks: ticks, max_heartbeat_delay_ms: maxLag,
      timing: result.temporal_diagnostics, lanes: Object.fromEntries([...progress].map(([key, { last: _, ...lane }]) => [key, lane])) };
    console.log("TEMPORAL_12_LANES", JSON.stringify(evidence));
    if (process.env.TEMPORAL_EVIDENCE) await writeFile(path.join(process.env.TEMPORAL_EVIDENCE, "12-lane.json"), JSON.stringify(evidence, null, 2));
  } finally { clearInterval(timer); }
}, 60_000);

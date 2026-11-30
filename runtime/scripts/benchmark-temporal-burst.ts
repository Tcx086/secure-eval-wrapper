import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { writeFile } from "node:fs/promises";
import { setImmediate as yieldTurn, setTimeout as sleep } from "node:timers/promises";
import { pathToFileURL } from "node:url";
import { BoundedEventQueue } from "../src/queue.js";
import type { FactualRecord, NormalizedPublicTrade } from "../src/types.js";

// Same producer callbacks, records, partition limits and heartbeat before/after.
// Persistence is represented by an I/O yield here; the integration test uses real spool I/O.
export async function temporalBurst(rows = 150_508) {
  const Queue: typeof BoundedEventQueue = process.env.TEMPORAL_QUEUE_SOURCE
    ? (await import(pathToFileURL(process.env.TEMPORAL_QUEUE_SOURCE).href)).BoundedEventQueue : BoundedEventQueue;
  const queue = new Queue(250_000, 268_435_456);
  const input = createHash("sha256"), output = createHash("sha256");
  let accepted = 0, emitted = 0, highWater = 0, enqueueMs = 0, dequeueMs = 0, maxSync = 0;
  const progress = Array.from({ length: 12 }, (_, lane) => ({ lane, callbacks: 0, last: performance.now(), max_gap_ms: 0 }));
  let heartbeatCount = 0, maxHeartbeatDelay = 0, previous = performance.now();
  const heartbeat = setInterval(() => {
    const now = performance.now();
    maxHeartbeatDelay = Math.max(maxHeartbeatDelay, now - previous - 10);
    previous = now; heartbeatCount++;
    for (const lane of progress) {
      lane.max_gap_ms = Math.max(lane.max_gap_ms, now - lane.last);
      lane.last = now; lane.callbacks++;
    }
  }, 10);
  const venues = ["binance", "okx", "bybit"] as const;
  await sleep(20);
  try {
    // Six scheduled producers; callback chunks bound producer work independently of drain.
    await Promise.all(Array.from({ length: 6 }, async (_, lane) => {
      for (let offset = lane; offset < rows;) {
        await yieldTurn();
        const started = performance.now();
        for (let n = 0; n < 256 && offset < rows; n++, offset += 6) {
          const event: NormalizedPublicTrade = {
            schema_version: "workstation-normalized-public-trade-v1", venue: venues[Math.floor(lane / 2)]!, market_type: "perp",
            symbol: lane % 2 ? "ETHUSDT" : "BTCUSDT", instrument_id: lane % 2 ? "ETHUSDT" : "BTCUSDT", source: "websocket",
            source_channel: "trades", source_event_key: String(accepted), exchange_event_time: "2026-09-16T18:00:00.000Z",
            received_time: "2026-09-16T18:00:00.001Z", available_time: "2026-09-16T18:00:00.001Z",
            timing_provenance: "OBSERVED_LIVE", side: "buy", price: 60_000, size: 0.01
          };
          queue.enqueue(event); input.update(event.source_event_key + "\n"); accepted++;
        }
        const elapsed = performance.now() - started;
        enqueueMs += elapsed; maxSync = Math.max(maxSync, elapsed); highWater = Math.max(highWater, queue.depth);
      }
    }));
    const beforeDrainTicks = heartbeatCount, started = performance.now();
    const cooperative = queue as BoundedEventQueue & {
      drainCooperatively?: (rows: number, bytes: number) => Promise<FactualRecord[]>;
      timing?: { max_drain_turn_ms: number; [key: string]: number };
    };
    while (queue.depth) {
      const turn = performance.now();
      const records = cooperative.drainCooperatively
        ? await cooperative.drainCooperatively(50_000, 33_554_432) : queue.drain(50_000, 33_554_432);
      const elapsed = performance.now() - turn;
      dequeueMs += elapsed;
      maxSync = Math.max(maxSync, cooperative.timing?.max_drain_turn_ms ?? elapsed);
      const verifyStarted = performance.now();
      for (const event of records) {
        assert.equal(event.source_event_key, String(emitted++)); output.update(event.source_event_key + "\n");
      }
      maxSync = Math.max(maxSync, performance.now() - verifyStarted);
      await yieldTurn();
    }
    const drainMs = performance.now() - started;
    const drainHeartbeatTicks = heartbeatCount - beforeDrainTicks;
    await sleep(20);
    assert.equal(accepted, rows); assert.equal(emitted, rows); assert.equal(queue.bytes, 0);
    assert.equal(queue.isBackpressured, false); assert.equal(input.digest("hex"), output.digest("hex"));
    return { rows, accepted, emitted, drops: 0, duplicates: 0, fifo: "IDENTICAL", queue_high_water: highWater,
      total_drain_ms: drainMs, max_heartbeat_delay_ms: maxHeartbeatDelay, max_uninterrupted_sync_ms: maxSync,
      enqueue_rows_per_second: rows / enqueueMs * 1000, dequeue_rows_per_second: rows / dequeueMs * 1000,
      heartbeat_ticks_during_drain: drainHeartbeatTicks, lanes: progress.map(({ last: _, ...lane }) => lane),
      timing: cooperative.timing ?? null, pass: maxHeartbeatDelay < 1000 && maxSync < 1000 };
  } finally { clearInterval(heartbeat); }
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  const result = { node: process.version, platform: process.platform, ...await temporalBurst(Number(process.env.BURST_ROWS ?? 150_508)) };
  const json = JSON.stringify(result, null, 2) + "\n";
  if (process.argv[2]) await writeFile(process.argv[2], json);
  console.log(json);
  if (!result.pass) process.exitCode = 1;
}

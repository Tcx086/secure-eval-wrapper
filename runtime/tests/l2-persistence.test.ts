import { mkdtemp, readFile, readdir, unlink } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import { setTimeout as delay } from "node:timers/promises";
import { describe, expect, it, vi } from "vitest";
import { IndependentCompactionRunner, type L2CompactionResult } from "../src/l2-compaction-runner.js";
import {
  L2CheckpointCadence,
  L2PersistenceCoordinator,
  L2SpoolStore,
  factContentHash,
  makeCheckpoint,
  makeControl,
  makeFrame,
  sourceFrameId,
  type ExactL2FrameRecord
} from "../src/l2-persistence.js";
import { ProcessOwner } from "../src/process-owner.js";
import { PythonBridge } from "../src/python-bridge.js";
import { testConfig } from "./helpers.js";

describe("exact L2 persistence boundary", () => {
  it("drains bounded metadata work before compaction and still rejects stalled finalizers", async () => {
    const runner = new IndependentCompactionRunner({} as PythonBridge, "unused");
    const empty: L2CompactionResult = {
      schema_version: "l2-compaction-result-v1", compactions: 0, source_parts: 0, output_parts: 0,
      input_rows: 0, output_rows: 0, duplicate_identities: 0, duplicates_reconciled: 0, logical_hashes: []
    };
    let remaining = 70;
    runner.compact = vi.fn(async () => ({ ...empty, planning_progress: --remaining > 0 ? 4096 : 0,
      maintenance_quiescent: remaining === 0 }));
    await expect(runner.finalize()).resolves.toMatchObject({ finalizer_invocations: 70, maintenance_quiescent: true });
    runner.compact = vi.fn().mockResolvedValue({ ...empty, planning_progress: 0, maintenance_quiescent: false });
    await expect(runner.finalize()).rejects.toThrow("COMPACTION_FINALIZER_NO_PROGRESS");
  });

  it("finalizes through bounded resumable child results until quiescent", async () => {
    const runner = new IndependentCompactionRunner({} as PythonBridge, "unused");
    const result = (compactions: number, maintenance_quiescent: boolean): L2CompactionResult => ({
      schema_version: "l2-compaction-result-v1", compactions, maintenance_quiescent,
      source_parts: compactions * 2, output_parts: compactions, input_rows: compactions * 2, output_rows: compactions * 2,
      duplicate_identities: 0, duplicates_reconciled: 0, logical_hashes: Array(compactions).fill("hash")
    });
    runner.compact = vi.fn()
      .mockResolvedValueOnce(result(8, false))
      .mockResolvedValueOnce(result(8, false))
      .mockResolvedValueOnce(result(2, true));
    await expect(runner.finalize(1, 1, 8)).resolves.toMatchObject({
      compactions: 18, source_parts: 36, finalizer_invocations: 3, maintenance_quiescent: true
    });
    expect(runner.compact).toHaveBeenCalledTimes(3);
  });

  it("uses domain-separated unambiguous identities and excludes capture metadata from content", () => {
    const first = frame();
    const retransmission = makeFrame({ ...withoutIds(first), cycle_id: "c2", stream_ordinal: "8", local_frame_ordinal: "8", received_time: 1_002, available_time: 1_003 });
    expect(retransmission.fact_content_hash).toBe(first.fact_content_hash);
    expect(retransmission.source_frame_id).not.toBe(first.source_frame_id);
    expect(factContentHash(withoutHashes(first))).toBe(first.fact_content_hash);
    const { source_frame_id: _source, ...occurrence } = first;
    expect(sourceFrameId(occurrence)).toBe(first.source_frame_id);
    expect(makeFrame({ ...withoutIds(first), bid_prices: ["10", "01"], bid_sizes: ["1", "23"] }).fact_content_hash)
      .not.toBe(makeFrame({ ...withoutIds(first), bid_prices: ["100", "1"], bid_sizes: ["2", "3"] }).fact_content_hash);
  });

  it("durably spools frames and controls in one total order", async () => {
    const root = await mkdtemp(path.join(tmpdir(), "l2-spool-"));
    const spool = new L2SpoolStore(root, 2, 1_000_000);
    const exact = frame();
    const control = makeControl({
      venue: "okx", market_type: "perpetual", symbol: "BTCUSDT", venue_symbol: "BTC-USDT-SWAP", cycle_id: "c1",
      stream_ordinal: "2", event_type: "BOOTSTRAP_COMPLETE", observed_time: 1_002, reason_code: null,
      related_source_frame_id: exact.source_frame_id, applied_through_source_frame_id: exact.source_frame_id
    });
    const batch = await spool.finalize([exact, control]);
    expect(batch.durable_latency_us).toBeGreaterThan(0);
    expect(await readdir(spool.pendingRoot)).toHaveLength(1);
    expect(JSON.parse(await readFile(batch.path, "utf8"))).toMatchObject({ row_count: 2, records: [exact, control] });
    await expect(spool.finalize([control, exact])).rejects.toThrow("stream_ordinal");
  });

  it("tolerates writer acknowledgements racing spool observation", async () => {
    const root = await mkdtemp(path.join(tmpdir(), "l2-spool-race-"));
    const spool = new L2SpoolStore(root);
    const batches = [];
    for (let index = 0; index < 50; index += 1) batches.push(await spool.finalize([frame()], [], 10_000 + index));
    const observations = Promise.all(Array.from({ length: 20 }, () => spool.listPending()));
    await Promise.all(batches.map((batch) => unlink(batch.path)));
    await expect(observations).resolves.toBeDefined();
    expect(await spool.listPending()).toEqual([]);
  });

  it("does not acknowledge before durability and only checkpoints LIVE books on cadence", async () => {
    const root = await mkdtemp(path.join(tmpdir(), "l2-ack-"));
    const spool = new L2SpoolStore(root);
    await expect(spool.finalize([])).rejects.toThrow("empty");
    expect(await spool.listPending()).toEqual([]);

    const input = {
      venue: "okx" as const, market_type: "perpetual" as const, symbol: "BTCUSDT", venue_symbol: "BTC-USDT-SWAP", cycle_id: "c1",
      checkpoint_time: 30_000, source_frame_id: "a".repeat(64), source_fact_content_hash: "b".repeat(64), source_stream_ordinal: "1",
      latest_received_time: 29_999, latest_available_time: 30_000, native_sequence_watermark: "10",
      bid_prices: ["100.00"], bid_sizes: ["1.0"], ask_prices: ["101.00"], ask_sizes: ["2.0"]
    };
    expect(makeCheckpoint(input, "UNTRUSTED")).toBeNull();
    const checkpoint = makeCheckpoint(input, "LIVE")!;
    const cadence = new L2CheckpointCadence();
    expect(cadence.due(checkpoint)).toBe(true);
    expect(cadence.due({ ...checkpoint, checkpoint_time: 59_999 })).toBe(false);
    expect(cadence.due({ ...checkpoint, checkpoint_time: 60_000 })).toBe(true);

    const bounded = new L2SpoolStore(path.join(root, "bounded"), 1, 1_000_000);
    await bounded.finalize([frame()], [], Date.now() - 1_000);
    await expect(bounded.finalize([frame()], [], Date.now())).rejects.toThrow("L2_SPOOL_BACKPRESSURE");
  });

  it("recovers crashes before/after spool durability and after commit before deletion", async () => {
    const root = await mkdtemp(path.join(tmpdir(), "l2-crash-"));
    const spool = new L2SpoolStore(path.join(root, "spool"));
    const crash = (wanted: string) => (observed: string) => { if (observed === wanted) throw new Error(`crash:${wanted}`); };
    await expect(spool.finalize([frame()], [], 1_000, crash("before_spool_durable"))).rejects.toThrow("before_spool_durable");
    expect(await spool.listPending()).toEqual([]);
    await expect(spool.finalize([frame()], [], 1_001, crash("after_spool_durable"))).rejects.toThrow("after_spool_durable");
    expect(await spool.listPending()).toHaveLength(1);

    const config = testConfig(root);
    const firstCoordinator = new L2PersistenceCoordinator(spool, new PythonBridge(config, new ProcessOwner("l2-crash:first")), path.join(root, "dataset"));
    const durable = (await spool.listPending())[0]!;
    await expect(firstCoordinator.persist(durable, "crash-e", crash("after_commit_marker_before_spool_delete"))).rejects.toThrow("after_commit_marker_before_spool_delete");
    await spool.finalize([makeFrame({ ...withoutIds(frame()), stream_ordinal: "2", local_frame_ordinal: "2" })], [], 1_002);
    expect(await spool.listPending()).toHaveLength(2);

    const restarted = new L2PersistenceCoordinator(spool, new PythonBridge(config, new ProcessOwner("l2-crash:restart")), path.join(root, "dataset"));
    expect((await restarted.recover("restart-f")).map((output) => output.rows_written)).toEqual([1, 1]);
    expect(await spool.listPending()).toEqual([]);
    await Promise.all([firstCoordinator.shutdown(), restarted.shutdown()]);
  }, 30_000);

  it("keeps one warm writer, restarts after death, and replays durable mixed-venue segments", async () => {
    const root = await mkdtemp(path.join(tmpdir(), "l2-persistent-"));
    const spool = new L2SpoolStore(path.join(root, "spool"), 4, 10_000_000);
    const owner = new ProcessOwner("l2-persistent");
    const coordinator = new L2PersistenceCoordinator(spool, new PythonBridge(testConfig(root), owner), path.join(root, "dataset"));
    try {
      const batches = await Promise.all((["binance", "okx", "bybit"] as const).map((venue, index) =>
        spool.finalize([venueFrame(venue, index + 1)], [], 2_000 + index)
      ));
      await coordinator.persist(batches[0]!, "warm-1");
      await coordinator.persist(batches[1]!, "warm-2");
      expect(coordinator.writer.spawnCount).toBe(1);
      expect(coordinator.writer.requestsServed).toBe(2);
      const status = await coordinator.status();
      expect(status).toMatchObject({ spool_rows: 1, writer_state: "READY" });
      expect(status.spool_bytes).toBeGreaterThan(0);
      expect(status.oldest_pending_age_ms).toBeGreaterThan(0);

      owner.stopExact(coordinator.writer.pid!);
      for (let index = 0; index < 100 && coordinator.writer.state !== "FAILED"; index += 1) await delay(10);
      expect(coordinator.writer.state).toBe("FAILED");
      expect((await spool.listPending()).map((batch) => batch.batch_id)).toEqual([batches[2]!.batch_id]);
      await coordinator.recover("restart-and-replay");
      expect(coordinator.writer.spawnCount).toBe(2);
      expect(await spool.listPending()).toEqual([]);
      const started = Date.now();
      await coordinator.shutdown(2_000);
      expect(Date.now() - started).toBeLessThan(2_500);
      expect(coordinator.writer.state).toBe("STOPPED");
    } finally {
      await coordinator.shutdown();
    }
  }, 30_000);

  it("keeps out-of-range exchange IDs exact until the Parquet boundary", () => {
    const exact = makeFrame({ ...withoutIds(frame()), seq_id: String(1n << 80n) });
    expect(exact.seq_id).toBe("1208925819614629174706176");
  });

  it("compacts through a separate one-shot process without double-reading source parts", async () => {
    const root = await mkdtemp(path.join(tmpdir(), "l2-compact-"));
    const spool = new L2SpoolStore(path.join(root, "spool"));
    const coordinator = new L2PersistenceCoordinator(spool, new PythonBridge(testConfig(root), new ProcessOwner("l2-compact")), path.join(root, "dataset"));
    try {
      for (const [index, venue] of (["okx", "okx"] as const).entries()) {
        const batch = await spool.finalize([venueFrame(venue, index + 1)], [], 3_000 + index);
        await coordinator.persist(batch, `part-${index}`);
      }
      const compacted = await coordinator.compact(1, 1, true);
      expect(coordinator.compactionRunner.last?.pid).not.toBe(coordinator.writer.pid);
      expect(coordinator.compactionRunner.pid).toBeUndefined();
      expect(coordinator.compactionRunner.last?.exit_code).toBe(0);
      expect(compacted).toMatchObject({ compactions: 1, source_parts: 2, input_rows: 2, output_rows: 2 });
      expect(coordinator.writer.spawnCount).toBe(1);
      expect((await coordinator.compact(1, 1, true)).compactions).toBe(0);
    } finally {
      await coordinator.shutdown();
    }
  }, 30_000);
});

function frame(): ExactL2FrameRecord {
  return makeFrame({
    venue: "okx", market_type: "perpetual", symbol: "BTCUSDT", venue_symbol: "BTC-USDT-SWAP", source: "websocket", event_type: "snapshot",
    cycle_id: "c1", stream_ordinal: "1", local_frame_ordinal: "1", exchange_event_time_native: "999", exchange_event_time_unit: "ms",
    received_time: 1_000, available_time: 1_001, first_update_id: null, final_update_id: null, previous_final_update_id: null,
    last_update_id: null, seq_id: "10", prev_seq_id: "-1", deprecated_checksum: "0", update_id: null, cross_sequence: null,
    bid_prices: ["100.00"], bid_sizes: ["1.000"], ask_prices: ["101.00"], ask_sizes: ["2.000"]
  });
}

function venueFrame(venue: "binance" | "okx" | "bybit", ordinal: number): ExactL2FrameRecord {
  const base = withoutIds(frame());
  return makeFrame({
    ...base, venue, venue_symbol: venue === "okx" ? "BTC-USDT-SWAP" : "BTCUSDT", cycle_id: `mixed-${venue}`,
    stream_ordinal: String(ordinal), local_frame_ordinal: String(ordinal),
    first_update_id: venue === "binance" ? "1" : null, final_update_id: venue === "binance" ? "2" : null,
    seq_id: venue === "okx" ? "10" : null, prev_seq_id: venue === "okx" ? "9" : null,
    deprecated_checksum: venue === "okx" ? "0" : null, update_id: venue === "bybit" ? "1" : null,
    cross_sequence: venue === "bybit" ? "2" : null
  });
}

function withoutIds(value: ExactL2FrameRecord): Omit<ExactL2FrameRecord, "schema_version" | "fact_content_hash" | "source_frame_id"> {
  const { schema_version: _schema, fact_content_hash: _fact, source_frame_id: _source, ...rest } = value;
  return rest;
}

function withoutHashes(value: ExactL2FrameRecord): Omit<ExactL2FrameRecord, "fact_content_hash" | "source_frame_id"> {
  const { fact_content_hash: _fact, source_frame_id: _source, ...rest } = value;
  return rest;
}

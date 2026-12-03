import { testL2Config } from "./helpers.js";
import { mkdtemp, readFile, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import { describe, expect, it, vi } from "vitest";
import { enforceWorkerCoverage, frameFromWorker, L2_CAPTURE_MAX_DURATION_MS, L2CaptureRun, type WorkerFact } from "../src/l2-capture.js";
import { loadL2Config } from "../src/l2-config.js";
import { PythonBridge } from "../src/python-bridge.js";

describe("explicit production-like L2 profile", () => {
  it.each([false,true])("L2 telemetry advances only after durable acknowledgment, including large batches (failure=%s)", async failure => {
    const root=await mkdtemp(path.join(tmpdir(),'l2-telemetry-'));
    const internal=new L2CaptureRun(await testL2Config(root),'telemetry') as any;
    const lane=internal.lanes.get('binance-BTCUSDT');
    const records=Array(150000).fill({schema_version:'exact-l2-frame-v1',available_time:1200});
    records[records.length-1]={schema_version:'exact-l2-frame-v1',available_time:1300};
    const batch={batch_id:'telemetry',path:'unused',rows:records.length};
    vi.spyOn(internal.writer,'writeSegments').mockResolvedValue([{rows_written:batch.rows,commit_marker:'marker',files:[]}]);
    vi.spyOn(lane.spool,'acknowledge').mockImplementation(async()=>{if(failure)throw Error('injected ack failure');});
    const failed=vi.spyOn(internal,'fail').mockResolvedValue(undefined);
    internal.scheduleLanding(lane,batch,batch.rows,records);await internal.landingQueue;
    if(failure) {expect(internal.lastAck).toBeNull();expect(internal.lastLaneAck.size).toBe(0);expect(failed).toHaveBeenCalledOnce();}
    else {expect(internal.lastLaneAck.get('binance-BTCUSDT')).toMatchObject({record:1300});expect(internal.lastAck.at).toBeGreaterThan(0);expect(failed).not.toHaveBeenCalled();}
  });
  it.each([false, true])("hands off generations outside the finalizer lock and cleans up on failure=%s", async failure => {
    const root = await mkdtemp(path.join(tmpdir(), "handoff-"));
    const loaded = await testL2Config(root);
    const order: string[] = [];
    const internal = new L2CaptureRun({ ...loaded, paths: { ...loaded.paths, state_root: root, dataset_root: root } }, "h", ["okx"], ["BTCUSDT"], {
      on_landed: async () => {}, on_barrier: async () => {},
      before_finalize: async () => {
        await internal.atMaintenanceBoundary(async () => { order.push("sealed"); });
        if (failure) throw Error("injected finalization death");
      }
    }) as any;
    for (const lane of internal.lanes.values()) {
      lane.connectionEstablished = true; lane.liveEntries = 1; lane.counters.normalized_facts = 1;
    }
    internal.recover = async () => {};
    internal.runWorker = async () => {}; // No network or live capture.
    internal.scheduleIndexObservation = () => {};
    internal.finalizeCompaction = async () => { order.push("finalize"); internal.maintenanceResult = "PASS"; };
    const shutdown = vi.spyOn(internal.writer, "shutdown").mockResolvedValue(undefined);
    const result = await internal.run(1);
    expect(order).toEqual(failure ? ["sealed"] : ["sealed", "finalize"]);
    expect(result.maintenance_result).toBe(failure ? "FAIL" : "PASS");
    expect(shutdown).toHaveBeenCalledOnce();
    internal.owner.stopAllOwned();
  });
  it("persists a failed forced child before publishing the final compaction summary", async () => {
    const root = await mkdtemp(path.join(tmpdir(), "l2-finalizer-exit-"));
    const loaded = await testL2Config(root);
    const internal = new L2CaptureRun({ ...loaded, storage: { minimum_free_bytes: 0 }, paths: { ...loaded.paths, state_root: root, dataset_root: root } }, "failure") as any;
    internal.compactionRunner.finalize = async () => {
      internal.compactionRunner.last = { pid: 123, exit_code: null, signal: "SIGTERM", error: "compactor timeout", result: null };
      throw new Error("compactor timeout");
    };
    await internal.finalizeCompaction();
    expect(internal.maintenanceResult).toBe("FAIL");
    expect(JSON.parse(await readFile(path.join(root, "failure/finalizer-invocations.jsonl"), "utf8")))
      .toMatchObject({ pid: 123, signal: "SIGTERM", error: "compactor timeout", result: null });
    expect(JSON.parse(await readFile(path.join(root, "failure/compactions.jsonl"), "utf8")))
      .toMatchObject({ finalization: true, error: "compactor timeout" });
  });
  it("publishes live observations, bounded trusted latency, terminal truth and abort separately", async () => {
    const root = await mkdtemp(path.join(tmpdir(), "l2-live-contract-"));
    const loaded = await testL2Config(root);
    const internal = new L2CaptureRun({ ...loaded, storage: { minimum_free_bytes: 0 }, paths: { ...loaded.paths, state_root: root, dataset_root: root } }, "live") as any;
    for (const lane of internal.lanes.values()) {
      lane.finalTrustState = "LIVE"; lane.connectionEstablished = true; lane.liveEntries = 1;
      lane.sourceCoverage = { last_received_frame_time: Date.now() };
      lane.spool.listPending = () => { throw new Error("hot scan"); };
      for (let i = 0; i < 10000; i++) lane.latency.trusted_view_ms.observe(i % 100);
      for (const name of ["exact_available_ms", "exact_to_spool_ms", "parquet_ack_ms"]) lane.latency[name].summary = () => { throw new Error("unneeded hot summary"); };
    }
    await internal.writeStatus();
    const read = async () => JSON.parse(await readFile(path.join(root, "live", "status.json"), "utf8"));
    const status = await read();
    expect(status.last_persisted_time).toBeNull();
    internal.lastAck = {at: 1234}; internal.lastLaneAck.set('binance-BTCUSDT', {at: 1234, record: 1200});
    await internal.writeStatus();
    expect((await read()).last_persisted_time).toBe(1234);
    expect((await read()).lanes.find((l: any)=>l.venue==='binance' && l.symbol==='BTCUSDT')).toMatchObject({last_persisted_time:1234,last_persisted_record:1200});
    expect(status.active_index.lifecycle).toBe("NOT_OBSERVED");
    expect(status.hot_status_pending_filesystem_reads).toBe(0);
    expect(JSON.stringify(status).length).toBeLessThan(16000);
    for (const lane of status.lanes) {
      expect(lane.trust_state).toBe("LIVE"); expect(lane.source_coverage.last_received_frame_time).toBeGreaterThan(0);
      expect(lane.latency.trusted_view_ms).toMatchObject({ samples: 10000, retained_samples: 8192, max: 99 });
      for (const key of ["p50", "p95", "p99", "p99_9"]) expect(lane.latency.trusted_view_ms[key]).toBeGreaterThan(0);
    }
    await internal.handleControl({ venue: "okx", symbol: "BTCUSDT", control: "disconnect", cycleId: "test", at: Date.now() });
    await internal.writeStatus();
    expect((await read()).lanes.find((lane: any) => lane.venue === "okx").trust_state).toBe("UNTRUSTED");
    for (const lane of internal.lanes.values()) for (const name of ["exact_available_ms", "exact_to_spool_ms", "parquet_ack_ms"]) delete lane.latency[name].summary;
    expect(internal.report().lanes.find((lane: any) => lane.venue === "okx").final_trust_state).toBe("UNTRUSTED");
    const binance = internal.lanes.get("binance-BTCUSDT"); binance.hadLive = true;
    await internal.handleControl({ venue: "binance", symbol: "BTCUSDT", control: "bootstrap_start", cycleId: "test", at: Date.now() });
    await internal.writeStatus();
    expect((await read()).lanes[0].trust_state).toBe("RESYNCING");
    await internal.fail(new Error("abort"), "test"); await internal.writeStatus();
    expect((await read()).lanes.every((lane: any) => lane.trust_state === "CAPTURE_ABORTED")).toBe(true);
  });
  it("shares maintenance ownership, preserves busy snapshots and runs eligible compaction after observation", async () => {
    const root = await mkdtemp(path.join(tmpdir(), "l2-observer-gate-"));
    const loaded = await testL2Config(root);
    const internal = new L2CaptureRun({ ...loaded, paths: { ...loaded.paths, state_root: root, dataset_root: root } }, "gate") as any;
    let resolve!: (value: any) => void;
    const observing = vi.spyOn(PythonBridge.prototype, "runModule").mockImplementation(() => new Promise(done => { resolve = done; }));
    const compact = vi.spyOn(internal.compactionRunner, "compact").mockResolvedValue({ maintenance_quiescent: true });
    try {
      internal.scheduleIndexObservation();
      internal.scheduleIndexObservation();
      expect(observing).toHaveBeenCalledTimes(1); expect(internal.activeIndex.skipped_busy).toBe(1);
      internal.committedForCompaction.set("group", { rows: loaded.compaction.target_rows, bytes: 0 });
      internal.scheduleCompaction(false); expect(compact).not.toHaveBeenCalled();
      resolve({ authority: "DERIVED / REBUILDABLE", health: "HEALTHY", lifecycle: "IDLE", observed_at: "2026-09-08T00:00:00Z", active_part_count: 2 });
      await internal.compactionTask; await internal.compactionTask;
      expect(compact).not.toHaveBeenCalled();
      internal.scheduleCompaction(false); await internal.compactionTask;
      expect(compact).toHaveBeenCalledTimes(1);
      expect(internal.activeIndex.active_part_count).toBe(2);
      observing.mockResolvedValue({ lifecycle: "SKIPPED_BUSY" });
      internal.scheduleIndexObservation(); await internal.compactionTask;
      expect(internal.activeIndex).toMatchObject({ health: "HEALTHY", active_part_count: 2, skipped_busy: 2 });
      observing.mockRejectedValue(new Error("index failure"));
      internal.scheduleIndexObservation(); await internal.compactionTask;
      expect(internal.activeIndex.health).toBe("DEGRADED"); expect(internal.failure).toBeNull();
      const lane = internal.lanes.values().next().value;
      internal.writer.writeSegments = async () => [{ rows_written: 1, files: [], commit_marker: "test" }];
      lane.spool.acknowledge = async () => {};
      internal.scheduleLanding(lane, { batch_id: "after-observer-failure", rows: 1, bytes: 1, created_at: Date.now(), path: "test" });
      await internal.landingQueue;
      expect(lane.counters.persisted_facts).toBe(1); expect(internal.failure).toBeNull();
      internal.committedForCompaction.set("group", { rows: loaded.compaction.target_rows, bytes: 0 });
      internal.scheduleIndexObservation();
      expect(compact).toHaveBeenCalledTimes(1); expect(observing).toHaveBeenCalledTimes(4);
      await internal.compactionTask;
    } finally { observing.mockRestore(); compact.mockRestore(); }
  });
  it("authorizes the fresh 24-hour certification window", () => {
    expect(L2_CAPTURE_MAX_DURATION_MS).toBe(86_400_000);
  });
  it("bounds long-run latency samples and retains only the slowest 64 frame diagnostics", async () => {
    const root = await mkdtemp(path.join(tmpdir(), "l2-bounded-telemetry-"));
    const loaded = await testL2Config(root);
    const config = { ...loaded, capture: { ...loaded.capture, max_batch_rows: 20_000 }, paths: { ...loaded.paths, state_root: root, dataset_root: root } };
    const internal = new L2CaptureRun(config, "bounded", ["okx"], ["BTCUSDT"]) as any;
    for (let i = 1; i <= 10_000; i++) {
      const fact = { ...workerFact("okx", "BTCUSDT"), localFrameOrdinal: String(i), receivedTime: String(i), availableTime: String(i + 1) };
      await internal.handleFact({ type: "fact", fact, result: { accepted: true, trustBefore: "LIVE", trustAfter: "LIVE" },
        exact_available_latency_ms: 1, trusted_view_latency_ms: i % 100,
        diagnostic: { raw_payload_bytes: 200, normalization_us: 3, apply_us: 4, trusted_topn_us: 5 } });
    }
    const lane = internal.report().lanes[0];
    expect(lane.latency.trusted_view_ms).toMatchObject({ samples: 10_000, retained_samples: 8_192, max: 99 });
    expect(lane.tail_latency_top_k).toHaveLength(64);
    expect(lane.tail_latency_top_k[0]).toMatchObject({ trusted_view_latency_ms: 99, raw_payload_bytes: 200, changed_bid_levels: 1, changed_ask_levels: 1 });
  });
  it("requests IPC shutdown and kills only an owned worker after the bounded grace", async () => {
    const root = await mkdtemp(path.join(tmpdir(), "l2-abort-"));
    const config = await testL2Config(root);
    const internal = new L2CaptureRun(config, "abort-test", ["okx"], ["BTCUSDT"]) as any;
    const send = vi.fn(), kill = vi.fn(), resume = vi.fn();
    internal.workerChildren.set(421, { connected: true, send, stdout: { resume } });
    internal.workerChildren.set(422, { connected: true, send });
    internal.owner.isOwned = (pid: number) => pid === 421;
    internal.owner.stopExact = kill;
    vi.useFakeTimers();
    try {
      internal.stopWorkers(); internal.stopWorkers();
      expect(send).toHaveBeenCalledTimes(1); expect(resume).toHaveBeenCalledOnce();
      expect(kill).not.toHaveBeenCalled();
      await vi.advanceTimersByTimeAsync(1999); expect(kill).not.toHaveBeenCalled();
      await vi.advanceTimersByTimeAsync(1); expect(kill).toHaveBeenCalledExactlyOnceWith(421, "SIGKILL");
    } finally { vi.useRealTimers(); }
  });
  it("survives 10000 concurrent live-status/ACK ledger cycles without reopening pending files", async () => {
    const root = await mkdtemp(path.join(tmpdir(), "l2-status-stress-"));
    const config = await testL2Config(root);
    const run = new L2CaptureRun({ ...config, storage: { minimum_free_bytes: 0 }, paths: { ...config.paths, state_root: root, dataset_root: root } }, "stress", ["okx"], ["BTCUSDT"]);
    const internal = run as any;
    const lane = [...internal.lanes.values()][0] as any;
    let writes = 0, acks = 0;
    internal.writer.writeSegments = async () => { writes++; return [{ rows_written: 1, files: [], commit_marker: "test" }]; };
    lane.spool.acknowledge = async () => { acks++; await Promise.resolve(); };
    lane.spool.listPending = () => { throw new Error("hot pending filesystem read"); };
    for (let i = 0; i < 10000; i++) {
      const batch = { batch_id: String(i), rows: 1, bytes: 100, created_at: Date.now(), path: "durable-test-batch" };
      internal.scheduleLanding(lane, batch);
      internal.scheduleLanding(lane, batch);
      await Promise.all([internal.writeStatus(), internal.landingQueue]);
    }
    await internal.writeStatus();
    expect(writes).toBe(10000); expect(acks).toBe(10000);
    expect(internal.pending.size).toBe(0); expect(internal.failure).toBeNull();
    await writeFile(path.resolve("../phase4c4-1-status-ack-stress.json"), JSON.stringify({ iterations: 10000, landing_calls: writes, acknowledgements: acks, final_spool_ledger: internal.pending.size, false_fatals: 0, duplicate_landing: 0, lost_batches: 0, real_status_writes: true, landing_and_ack_mocked: true }));
  }, process.platform === 'win32' ? 180_000 : 60_000);
  it("keeps status off hot files and retains ledger until ACK, including recovery", async () => {
    const root = await mkdtemp(path.join(tmpdir(), "l2-ledger-"));
    const config = await testL2Config(root);
    const run = new L2CaptureRun({ ...config, storage: { minimum_free_bytes: 0 }, paths: { ...config.paths, state_root: root, dataset_root: root } }, "ledger", ["okx"], ["BTCUSDT"]);
    const internal = run as any;
    const lane = [...internal.lanes.values()][0] as any;
    lane.records.push(frameFromWorker(workerFact("okx", "BTCUSDT"), "1"));
    let finish!: () => void;
    const ack = new Promise<void>((resolve) => { finish = resolve; });
    internal.writer.writeSegments = vi.fn(async () => [{ rows_written: 1, files: [], commit_marker: "test" }]);
    lane.spool.acknowledge = vi.fn(async () => ack);
    expect(internal.pending.size).toBe(0);
    await internal.flushLane(lane);
    expect(internal.pending.size).toBe(1);
    const batch = [...internal.pending.values()][0];
    internal.scheduleLanding(lane, batch);
    lane.spool.listPending = vi.fn(() => { throw new Error("hot disk scan"); });
    await internal.writeStatus();
    expect(internal.pending.size).toBe(1);
    finish(); await internal.landingQueue;
    expect(internal.pending.size).toBe(0);
    expect(internal.writer.writeSegments).toHaveBeenCalledTimes(1);
    expect(lane.spool.listPending).not.toHaveBeenCalled();
    lane.spool.listPending = vi.fn(async () => [batch]);
    lane.spool.acknowledge = vi.fn(async () => { expect(internal.pending.size).toBe(1); });
    await internal.recover();
    expect(internal.pending.size).toBe(0);
    expect(lane.spool.listPending).toHaveBeenCalledTimes(1);
    const status = JSON.parse(await readFile(path.join(root, "ledger", "status.json"), "utf8"));
    expect(status).toMatchObject({ spool_rows: 1, hot_status_pending_filesystem_reads: 0 });
  });

  it("preserves the original storage error and parent abort truth even when evidence writing fails", async () => {
    const root = await mkdtemp(path.join(tmpdir(), "l2-fatal-"));
    const config = await testL2Config(root);
    const run = new L2CaptureRun({ ...config, paths: { ...config.paths, state_root: root, dataset_root: root } }, "fatal", ["okx"], ["BTCUSDT"]);
    const internal = run as any;
    const lane = [...internal.lanes.values()][0] as any;
    lane.finalTrustState = "LIVE";
    const error = Object.assign(new Error("disk denied"), { code: "EPERM", errno: -4048, syscall: "open", path: "pending.json" });
    await internal.fail(error, "spool_finalize", "okx-BTCUSDT");
    const incident = JSON.parse(await readFile(path.join(root, "fatal", "storage-fatal-incident.json"), "utf8"));
    expect(incident).toMatchObject({ event: "CAPTURE_ABORT", code: "EPERM", errno: -4048, stack: error.stack, operation: "spool_finalize" });
    expect(internal.report().lanes[0]).toMatchObject({ final_trust_state: "CAPTURE_ABORTED", last_observed_trust_state: "LIVE", capture_aborted: true });
    internal.failure = null;
    internal.runRoot = path.join(root, "fatal", "storage-fatal-incident.json", "not-a-directory");
    await expect(internal.fail(error, "spool_finalize")).resolves.toBeUndefined();
    expect(internal.failure).toBe(error);
  });
  it("fails a zero-code worker after 20 minutes of a requested two hours", () => {
    expect(() => enforceWorkerCoverage({ type: "worker_complete", exit_code: 0, requested_duration_ms: 7_200_000,
      elapsed_ms: 1_200_000, expected_stop: true, stopReason: "all_connections_closed" }, 7_200_000, ["BTCUSDT"])).toThrow("L2_WORKER_EARLY_EXIT");
    const completion = { type: "worker_complete", requested_duration_ms: 7_200_000, elapsed_ms: 7_200_100,
      expected_stop: true, stopReason: "max_runtime_reached", source_live_at_stop: ["BTCUSDT"], completed_at: new Date(7_200_100).toISOString(),
      l2: { venues: [{ symbol: "BTCUSDT", firstLiveAt: new Date(100).toISOString(), longestSourceGapMs: 500,
        totalLiveMs: 7_199_600, totalNonLiveMs: 500, lastBookFrameAt: 7_200_000 }] } };
    expect(() => enforceWorkerCoverage(completion, 7_200_000, ["BTCUSDT"])).not.toThrow();
    completion.l2.venues[0]!.lastBookFrameAt = 1_200_000;
    expect(() => enforceWorkerCoverage(completion, 7_200_000, ["BTCUSDT"])).toThrow("L2_SOURCE_COVERAGE_INCOMPLETE");
  });
  it("is isolated from Research-First V2 and fixes the three-worker/six-lane topology", async () => {
    const file = path.resolve("config", "l2-research-capture-v1.json");
    const config = await loadL2Config(file);
    expect(config.venues).toEqual(["binance", "okx", "bybit"]);
    expect(config.symbols).toEqual(["BTCUSDT", "ETHUSDT"]);
    expect(config.capture.checkpoint_interval_ms).toBe(30_000);
    expect(await readFile(path.resolve("config", "research-first-capture-v2.json"), "utf8")).not.toContain("l2-research-capture-v1");
  });

  it("maps mixed BTC/ETH venue facts without changing exact decimal text or identities", () => {
    const facts = (["binance", "okx", "bybit"] as const).flatMap((venue) => (["BTCUSDT", "ETHUSDT"] as const).map((symbol) => workerFact(venue, symbol)));
    const first = facts.map((fact, index) => frameFromWorker(fact, String(index + 1)));
    const second = facts.map((fact, index) => frameFromWorker(fact, String(index + 1)));
    expect(first.map((frame) => [frame.symbol, frame.bid_prices[0], frame.bid_sizes[0]])).toEqual(facts.map((fact) => [fact.symbol, "3500.010", "1.2300"]));
    expect(first.map((frame) => frame.source_frame_id)).toEqual(second.map((frame) => frame.source_frame_id));
    expect(new Set(first.map((frame) => frame.source_frame_id)).size).toBe(6);
  });

  it("does not schedule a compaction scan before a partition reaches its target", async () => {
    const root = await mkdtemp(path.join(tmpdir(), "l2-compaction-gate-"));
    const loaded = await testL2Config(root);
    const run = new L2CaptureRun({ ...loaded, paths: { ...loaded.paths, state_root: root, dataset_root: root } }, "gate", ["okx"], ["BTCUSDT"]);
    let calls = 0;
    const internal = run as any;
    internal.compactionRunner.compact = async () => { calls += 1; return { schema_version: "l2-compaction-result-v1", compactions: 0 }; };
    internal.scheduleCompaction(false);
    await internal.compactionTask;
    expect(calls).toBe(0);
    internal.committedForCompaction.set("partition", { bytes: run.config.compaction.target_bytes, rows: 1 });
    internal.scheduleCompaction(false);
    await internal.compactionTask;
    expect(calls).toBe(1);
  });

  it("keeps landing independent, skips busy maintenance ticks and preserves new eligibility", async () => {
    const root = await mkdtemp(path.join(tmpdir(), "l2-independent-"));
    const config = await testL2Config(root);
    const run = new L2CaptureRun({ ...config, paths: { ...config.paths, state_root: root, dataset_root: root } }, "isolation", ["okx"], ["BTCUSDT"]);
    const internal = run as any;
    let finish!: (result: any) => void;
    let calls = 0;
    internal.compactionRunner.compact = () => { calls += 1; return new Promise((resolve) => { finish = resolve; }); };
    const landing = internal.landingQueue;
    internal.committedForCompaction.set("partition", { bytes: config.compaction.target_bytes, rows: 1 });
    internal.scheduleCompaction(false);
    for (let i = 0; i < 20; i += 1) internal.scheduleCompaction(false);
    expect(internal.landingQueue).toBe(landing);
    await landing;
    expect(calls).toBe(1);
    expect(internal.compactionRunner.skippedBusy).toBe(20);
    internal.committedForCompaction.get("partition").bytes += 123;
    finish({ schema_version: "l2-compaction-result-v1", compactions: 1 });
    await internal.compactionTask;
    expect(internal.committedForCompaction.get("partition").bytes).toBe(123);
    internal.compactionRunner.compact = async () => { throw new Error("maintenance crash"); };
    internal.scheduleCompaction(true);
    await internal.compactionTask;
    expect(internal.failure).toBeNull();
  });

  it("retains landing age fail-closed thresholds independently of maintenance", async () => {
    const root = await mkdtemp(path.join(tmpdir(), "l2-health-"));
    const config = await testL2Config(root);
    const run = new L2CaptureRun({ ...config, paths: { ...config.paths, state_root: root, dataset_root: root } }, "health", ["okx"], ["BTCUSDT"]);
    const internal = run as any;
    await internal.writeStatus();
    const status = async () => JSON.parse(await readFile(path.join(root, "health", "status.json"), "utf8"));
    expect((await status()).landing_health).toBe("HEALTHY");
    internal.compactionRunner.last = { error: "worker crashed" };
    await internal.writeStatus();
    expect(await status()).toMatchObject({ landing_health: "HEALTHY", compaction_health: "FAILED", spool_rows: 0 });
    internal.pending.set("pending", { created_at: Date.now() - config.spool.degraded_age_ms - 1, lane: "okx-BTCUSDT", rows: 1, bytes: 1 });
    await internal.writeStatus();
    expect((await status()).landing_health).toBe("DEGRADED");
    internal.pending.get("pending").created_at = Date.now() - config.spool.failed_age_ms - 1;
    await internal.writeStatus();
    expect(internal.failure?.message).toBe("L2_BACKPRESSURE_FAILED");
    expect((await status()).landing_health).toBe("FAILED");
  });

  it("does not report readiness PASS when factual capture passed but final maintenance failed", async () => {
    const root = await mkdtemp(path.join(tmpdir(), "l2-readiness-"));
    const loaded = await testL2Config(root);
    const run = new L2CaptureRun({ ...loaded, paths: { ...loaded.paths, state_root: root, dataset_root: root } }, "readiness", ["okx"], ["BTCUSDT"]);
    const internal = run as any;
    internal.maintenanceResult = "FAIL";
    expect(internal.report()).toMatchObject({ capture_result: "PASS", maintenance_result: "FAIL", readiness_result: "FAIL", result: "FAILED" });
  });
});

function workerFact(venue: "binance" | "okx" | "bybit", symbol: "BTCUSDT" | "ETHUSDT"): WorkerFact {
  return {
    venue, symbol, venueSymbol: venue === "okx" ? `${symbol.slice(0, 3)}-USDT-SWAP` : symbol,
    market: "perpetual", source: "websocket", eventType: "delta", cycleId: `${venue}-${symbol}`,
    localFrameOrdinal: "1", exchangeEventTime: "1000", receivedTime: "1001", availableTime: "1002",
    bids: [{ priceText: "3500.010", sizeText: "1.2300" }], asks: [{ priceText: "3500.020", sizeText: "2.000" }],
    integrity: venue === "binance" ? { venue, kind: "delta", firstUpdateId: "1", finalUpdateId: "2", previousFinalUpdateId: "0" }
      : venue === "okx" ? { venue, seqId: "2", prevSeqId: "1", deprecatedChecksum: "0" }
        : { venue, updateId: "2", crossSequence: "3", continuity: "monotonic-only" }
  };
}

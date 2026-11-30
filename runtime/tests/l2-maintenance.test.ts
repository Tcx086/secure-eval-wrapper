import { testL2Config } from "./helpers.js";
import { mkdtemp, readFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import { describe, it, expect, vi } from "vitest";
import { IndependentCompactionRunner, type L2CompactionResult } from "../src/l2-compaction-runner.js";
import { L2CaptureRun } from "../src/l2-capture.js";
import { PythonBridge } from "../src/python-bridge.js";
import { ProcessOwner } from "../src/process-owner.js";

const result = (quiescent = false) => ({ schema_version: "l2-compaction-result-v1", compactions: 4,
  source_parts: 8, output_parts: 4, input_rows: 8, output_rows: 8, duplicate_identities: 0,
  duplicates_reconciled: 0, logical_hashes: [], maintenance_quiescent: quiescent } as L2CompactionResult);

describe("bounded maintenance contracts", () => {
  it("drains queued landing between hourly maintenance turns and refreshes the index", async () => {
    const root = await mkdtemp(path.join(tmpdir(), "l2-turns-"));
    const config = await testL2Config(root);
    const run = new L2CaptureRun(config, "hourly-turns") as any;
    const events: string[] = [];
    let at = 1_000_000, release!: () => void;
    run.startedAt = at; run.activeIndex.observed_at = new Date(at).toISOString();
    const clock = vi.spyOn(Date, "now").mockImplementation(() => at);
    const observer = vi.spyOn(PythonBridge.prototype, "runModule").mockImplementation(async () =>
      ({ authority: "DERIVED / REBUILDABLE", health: "HEALTHY", observed_at: new Date(at).toISOString() }));
    try {
      const first = run.atMaintenanceBoundary(async () => {
        events.push("first");
        await new Promise<void>(resolve => { release = resolve; });
        at += 110_000;
      });
      await vi.waitFor(() => expect(events).toEqual(["first"]));
      run.landingQueue = run.landingQueue.then(() => { events.push("landed"); });
      const second = run.atMaintenanceBoundary(async () => { events.push("second"); at += 110_000; });
      release();
      await Promise.all([first, second]);
      expect(events).toEqual(["first", "landed", "second"]);
      expect(observer).toHaveBeenCalledTimes(2);
      expect(run.activeIndex.stale_while_idle_count ?? 0).toBe(0);
      expect(run.certificationMaintenance).toBe(false);
    } finally { clock.mockRestore(); observer.mockRestore(); }
  });
  it("starts idle grace at child completion before asynchronous evidence writes", async () => {
    const root = await mkdtemp(path.join(tmpdir(), "maintenance-boundary-"));
    const config = await testL2Config(root);
    const run = new L2CaptureRun({ ...config, paths: { ...config.paths, state_root: root, dataset_root: root } }, "boundary") as any;
    let at = 1_000_000;
    run.startedAt = at; run.activeIndex.observed_at = new Date(at).toISOString();
    const clock = vi.spyOn(Date, "now").mockImplementation(() => at);
    run.compactionRunner.compact = async () => { at += 300_001; return result(true); };
    run.progress = () => { run.updateObservationFreshness(); return {}; };
    try {
      run.scheduleCompaction(true); await run.compactionTask;
      expect(run.activeIndex.stale_while_idle_count ?? 0).toBe(0);
      expect(run.activeIndex.freshness).toBe("POST_MAINTENANCE_GRACE");
    } finally { clock.mockRestore(); }
  });
  it("keeps ordinary 60-second ticks when observations take time", async () => {
    const root = await mkdtemp(path.join(tmpdir(), "maintenance-cadence-"));
    const config = await testL2Config(root);
    const run = new L2CaptureRun({ ...config, paths: { ...config.paths, state_root: root, dataset_root: root } }, "cadence") as any;
    const start = 1_000_000;
    let at = start;
    run.startedAt = start;
    const clock = vi.spyOn(Date, "now").mockImplementation(() => at);
    const observer = vi.spyOn(PythonBridge.prototype, "runModule").mockImplementation(async () => {
      at += 16_000;
      return { authority: "DERIVED / REBUILDABLE", health: "HEALTHY", observed_at: new Date(at).toISOString() };
    });
    try {
      for (let tick = 0; tick < 3; tick++) { at = start + tick * 60_000; run.scheduleIndexObservation(); await run.compactionTask; }
      expect(run.activeIndex.success).toBe(3);
    } finally { observer.mockRestore(); clock.mockRestore(); }
  });
  it("publishes FINALIZING before the child and preserves capture PASS on maintenance failure", async () => {
    const root = await mkdtemp(path.join(tmpdir(), "maintenance-status-"));
    const config = await testL2Config(root);
    const run = new L2CaptureRun({ ...config, storage: { minimum_free_bytes: 0 }, paths: { ...config.paths, state_root: root, dataset_root: root } }, "status") as any;
    run.maintenanceStopping = true;
    run.compactionRunner.finalize = async () => {
      const status = JSON.parse(await readFile(path.join(root, "status/status.json"), "utf8"));
      expect(status).toMatchObject({ capture_state: "CAPTURE_COMPLETE", maintenance_state: "FINALIZING", capture_result: "PASS" });
      throw new Error("COMPACTION_FINALIZER_NO_PROGRESS");
    };
    await run.finalizeCompaction();
    expect(run.report()).toMatchObject({ capture_result: "PASS", maintenance_result: "FAIL", readiness_result: "FAIL" });
  });
  it("survives four useful children consuming more than one child budget", async () => {
    let at = 1_000_000, calls = 0;
    const clock = vi.spyOn(Date, "now").mockImplementation(() => at);
    try {
      const runner = new IndependentCompactionRunner({} as PythonBridge, "unused");
      runner.compact = async () => { at += 160_000; return result(++calls === 6); };
      const output = await runner.finalize();
      expect(output).toMatchObject({ finalizer_invocations: 6, maintenance_quiescent: true, finalizer_total_runtime_ms: 960_000 });
      expect(output).toMatchObject({ per_invocation_timeout_ms: 600_000, finalizer_invocation_limit: 128, finalizer_total_budget_ms: 46_800_000 });
      expect(calls).toBe(6);
    } finally { clock.mockRestore(); }
  });

  it("fails the first no-progress child and bounds useful but endless work", async () => {
    const runner = new IndependentCompactionRunner({} as PythonBridge, "unused");
    runner.compact = vi.fn().mockResolvedValue({ ...result(), compactions: 0, retired_source_parts: 0, eligible_group_count: 5 });
    await expect(runner.finalize()).rejects.toThrow("COMPACTION_FINALIZER_NO_PROGRESS");
    expect(runner.compact).toHaveBeenCalledTimes(1);
    runner.compact = vi.fn().mockResolvedValue(result());
    await expect(runner.finalize()).rejects.toThrow("COMPACTION_FINALIZER_BUDGET_EXHAUSTED");
    expect(runner.compact).toHaveBeenCalledTimes(128);
    runner.compact = vi.fn().mockRejectedValue(new Error("COMPACTION_LINEAGE_CONFLICT"));
    await expect(runner.finalize()).rejects.toThrow("COMPACTION_LINEAGE_CONFLICT");
    expect(runner.compact).toHaveBeenCalledTimes(1);
  });

  it("kills a timed-out child and never launches the next child", async () => {
    const owner = new ProcessOwner("maintenance-timeout-test");
    const spawn = owner.spawn.bind(owner);
    const launches = vi.spyOn(owner, "spawn").mockImplementation((job) => spawn(job, process.execPath, ["-e", "setTimeout(()=>{}, 10000)"], { stdio: ["ignore", "pipe", "pipe"] }));
    const runner = new IndependentCompactionRunner(new PythonBridge({ paths: { python_path: process.execPath, backtest_root: process.cwd() } }, owner), "unused", 30);
    await expect(runner.finalize()).rejects.toThrow("compactor timeout");
    expect(launches).toHaveBeenCalledTimes(1);
    expect(runner.health).toBe("FAILED");
    expect(runner.active).toBeUndefined();
  });

  it("defers during long healthy children, gives boundary turns, and exposes true idle/hung failures", async () => {
    const root = await mkdtemp(path.join(tmpdir(), "maintenance-fairness-"));
    const config = await testL2Config(root);
    const run = new L2CaptureRun({ ...config, paths: { ...config.paths, state_root: root, dataset_root: root } }, "fairness") as any;
    let at = 1_000_000, children = 0, overlap = 0;
    run.startedAt = at;
    run.activeIndex.observed_at = new Date(at).toISOString();
    const clock = vi.spyOn(Date, "now").mockImplementation(() => at);
    const observer = vi.spyOn(PythonBridge.prototype, "runModule").mockImplementation(async () => {
      if (run.compactionRunner.active) overlap++;
      return { authority: "DERIVED / REBUILDABLE", health: "HEALTHY", observed_at: new Date(at).toISOString() };
    });
    run.compactionRunner.compact = () => {
      children++;
      run.compactionRunner.startedAt = at;
      const active = Promise.resolve().then(() => {
        for (let tick = 0; tick < 4; tick++) { at += 60_000; run.scheduleIndexObservation(); }
        expect(run.activeIndex.freshness).toBe("DEFERRED_BY_MAINTENANCE");
        return { ...result(children === 3), eligible_group_count: 16 - children * 4, selected_group_count: 4 };
      }).finally(() => { run.compactionRunner.active = undefined; });
      run.compactionRunner.active = active;
      return active;
    };
    try {
      run.scheduleCompaction(true);
      while (run.compactionTask) await run.compactionTask;
      expect(children).toBe(3); expect(overlap).toBe(0);
      expect(run.activeIndex.success).toBe(3);
      expect(run.activeIndex.freshness).toBe("FRESH");
      expect(run.activeIndex.stale_while_idle_count ?? 0).toBe(0);
      expect(run.activeIndex.max_raw_observation_age_ms).toBe(240_000);
      expect(run.activeIndex.max_consecutive_compaction_children_without_observer).toBe(1);
      at += 240_001; run.updateObservationFreshness();
      expect(run.activeIndex.freshness).toBe("STALE_WHILE_IDLE");
      expect(run.report().observability_result).toBe("FAIL");
      run.compactionRunner.active = Promise.resolve(result()); run.compactionRunner.startedAt = at - 600_001;
      run.updateObservationFreshness();
      expect(run.activeIndex.freshness).toBe("FAILED");
      expect(run.activeIndex.maintenance_failure).toBe("MAINTENANCE_FAILED");
    } finally { clock.mockRestore(); observer.mockRestore(); }
  });
});

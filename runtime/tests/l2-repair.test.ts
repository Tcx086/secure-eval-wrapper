import { testL2Config } from "./helpers.js";
import { mkdtemp, readFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import { describe, it, expect, vi } from "vitest";
import { L2CaptureRun } from "../src/l2-capture.js";
import { PythonBridge } from "../src/python-bridge.js";

async function harness() {
  const root = await mkdtemp(path.join(tmpdir(), "l2-repair-"));
  const config = await testL2Config(root);
  const run = new L2CaptureRun({ ...config, storage: { minimum_free_bytes: 0 }, paths: { ...config.paths, state_root: root, dataset_root: root } }, "repair", ["bybit"], ["BTCUSDT"]) as any;
  return { run, root };
}

describe("phase 4c4.10 repair", () => {
  it("bounds no-ops at cadence through six hours, observes freshly and continues only proven groups", async () => {
    const { run } = await harness();
    const clock = vi.spyOn(Date, "now");
    const start = Math.floor(Date.now() / 3_600_000) * 3_600_000;
    run.startedAt = start; run.lastCompactionHour = start / 3_600_000;
    let at = start, eligible = 0, calls = 0, noops = 0;
    clock.mockImplementation(() => at);
    const observer = vi.spyOn(PythonBridge.prototype, "runModule").mockImplementation(async () => ({ authority: "DERIVED / REBUILDABLE", health: "HEALTHY", observed_at: new Date(at).toISOString() }));
    run.compactionRunner.compact = async () => {
      calls++; const selected = Math.min(eligible, 4); if (!selected) noops++;
      const result = { compactions: selected, eligible_group_count: eligible, selected_group_count: selected, maintenance_quiescent: false };
      eligible -= selected; return result;
    };
    try {
      for (let minute = 0; minute < 360; minute++) {
        at = start + minute * 60_000;
        run.committedForCompaction.set("current-hour", { bytes: 1e9, rows: 1e6 });
        if (minute % 5 === 0) { run.scheduleCompaction(false); await run.compactionTask; }
        run.scheduleIndexObservation(); await run.compactionTask;
        expect(run.compactionDue).toBe(false);
      }
      expect(calls).toBe(72); expect(noops).toBe(72);
      expect(run.activeIndex.success).toBe(360); expect(run.activeIndex.skipped_busy).toBe(0);
      expect(run.activeIndex.max_observation_age_ms).toBeLessThanOrEqual(60_000);
      at += 60_000; eligible = 10;
      run.scheduleCompaction(false);
      while (run.compactionTask) await run.compactionTask;
      expect(calls).toBe(75); expect(eligible).toBe(0);
      run.scheduleIndexObservation(); await run.compactionTask;
      expect(run.activeIndex.success).toBe(361);
      console.log(JSON.stringify({ compactor_invocations: calls, noops, observer_success: run.activeIndex.success, observer_skips: run.activeIndex.skipped_busy, max_observation_age_ms: run.activeIndex.max_observation_age_ms }));
    } finally { clock.mockRestore(); observer.mockRestore(); }
  });

  for (const mode of ["source", "busy", "unsafe"] as const) it(`A1-A4 abort finalization: ${mode}`, async () => {
    const { run, root } = await harness();
    run.scheduleIndexObservation = () => {};
    const finalize = vi.spyOn(run.compactionRunner, "finalize").mockResolvedValue({ maintenance_quiescent: true });
    run.runWorker = async () => {
      if (mode === "busy") run.compactionTask = new Promise<void>(resolve => setTimeout(resolve, 5))
        .finally(() => { run.compactionTask = undefined; });
      if (mode === "unsafe") await run.fail(new Error("ambiguous spool finalize"), "spool_finalize");
      throw new Error("source_continuity_failed");
    };
    const result = await run.run(100);
    expect(result.capture_result).toBe("FAIL"); expect(result.readiness_result).toBe("FAIL");
    expect(result.maintenance_result).toBe(mode === "unsafe" ? "NOT_RUN_UNSAFE" : "PASS");
    expect(finalize).toHaveBeenCalledTimes(mode === "unsafe" ? 0 : 1);
    const status = JSON.parse(await readFile(path.join(root, "repair/status.json"), "utf8"));
    expect(status).toMatchObject({ capture_state: "CAPTURE_ABORTED", capture_result: "FAIL" });
    expect(status.capture_failed_at).toBeTruthy();
  });

  it("normalization rejection prevents readiness despite persisted validity", async () => {
    const { run } = await harness();
    run.maintenanceResult = "PASS";
    await run.ingest({ type: "transport_diagnostic", venue: "okx", event_type: "NORMALIZATION_REJECTED" });
    expect(run.report()).toMatchObject({ capture_result: "PASS", readiness_result: "FAIL", normalization_rejections: 1, readiness_blockers: ["SOURCE_NORMALIZATION_REJECTIONS"] });
  });
});

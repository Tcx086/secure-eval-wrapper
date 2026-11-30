import { describe, it, expect, vi } from "vitest";
import { mkdtemp } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import { LaneHealth } from "../src/lane-health.js";
import { ReconnectBudget } from "../src/reconnect.js";
import { L2CaptureRun } from "../src/l2-capture.js";
import { testL2Config } from "./helpers.js";

describe("source resilience", () => {
  it("caps exhausted worker cooldown at 60 seconds and continues offering retries", () => {
    const budget = new ReconnectBudget({ delays_ms: [1000], max_delay_ms: 60000, max_restarts_per_hour: 12, terminal_failures: 1, cooldown_ms: 300000 });
    expect(budget.next(0)).toEqual({ state: "TERMINAL_DEGRADED", delay_ms: 60000 });
    expect(budget.next(60000)).toEqual({ state: "TERMINAL_DEGRADED", delay_ms: 60000 });
  });
  it("reports LIVE -> RECOVERING -> DOWN -> LIVE with fact age and recovery duration", () => {
    const lane = new LaneHealth(0);
    expect(lane.snapshot(true, 0, 100)).toMatchObject({ health: "LIVE", last_fact_age_ms: 100 });
    expect(lane.snapshot(false, 0, 200)).toMatchObject({ health: "RECOVERING", recovery_duration_ms: 0 });
    expect(lane.snapshot(false, 0, 60200)).toMatchObject({ health: "DOWN", recovery_duration_ms: 60000 });
    expect(lane.snapshot(false, 0, 360201)).toMatchObject({ health: "DOWN", down_duration_ms: 300001 });
    expect(lane.snapshot(true, 360202, 360202)).toMatchObject({ health: "LIVE", recovery_duration_ms: 0 });
  });

  it("restarts a crashed L2 worker while its peer completes and coverage stays failed", async () => {
    const root = await mkdtemp(path.join(tmpdir(), "source-retry-"));
    const run = new L2CaptureRun(await testL2Config(root), "retry") as any;
    const calls: string[] = [];
    run.runWorkerAttempt = vi.fn(async (venue: string) => {
      calls.push(venue);
      if (venue === "binance" && calls.filter(v => v === venue).length === 1) throw Error("injected worker crash");
    });
    const fail = vi.spyOn(run, "fail");
    await Promise.all([run.runWorker("binance", 3000, 100), run.runWorker("okx", 3000, 100)]);
    expect(calls).toEqual(["binance", "okx", "binance"]);
    expect(fail).not.toHaveBeenCalled();
    expect(run.workerCoverage.binance.map((a: any) => a.result)).toEqual(["FAIL", "PASS"]);
    expect(run.workerCoverage.okx.map((a: any) => a.result)).toEqual(["PASS"]);
    expect(run.report().capture_result).toBe("FAIL");
  });
});

it.each(["v2-producer-barrier-v1", "v2-producer-barrier-v2"])("L2 landing keeps %s restart semantics and drains before receipt", async schema => {
  const root = await mkdtemp(path.join(tmpdir(), "barrier-drain-"));
  const order: string[] = [], receipts: any[] = [];
  const run = new L2CaptureRun(await testL2Config(root), "barrier", undefined, undefined, {
    barrier_schema: schema, on_landed: async () => {}, on_barrier: async receipt => { order.push("receipt"); receipts.push(receipt); }
  }) as any;
  run.interruptedVenues.add("binance");
  run.flushAll = async () => { order.push("flush"); };
  run.landingQueue = Promise.resolve().then(() => { order.push("landed"); });
  await run.handle({ type: "hourly_barrier", schema_version: schema, producer: "binance:MBP_L2", result: "PASS" });
  expect(order.at(-1)).toBe("receipt");
  expect(receipts[0]).toMatchObject({ durable_barrier: "PASS", result: schema.endsWith("v1") ? "FAIL" : "PASS" });
  await expect(run.handle({ type: "hourly_barrier", schema_version: "unknown" })).rejects.toThrow("unexpected V2 barrier");
});

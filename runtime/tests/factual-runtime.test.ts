import { once } from "node:events";
import { mkdtemp, open } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import { describe, expect, it } from "vitest";
import { configIdentity, resolveConfigPath, validateConfig } from "../src/config.js";
import { ProcessOwner } from "../src/process-owner.js";
import { evaluateSimplePreflight } from "../src/preflight.js";
import { ReconnectBudget } from "../src/reconnect.js";
import { RecoveryManager } from "../src/recovery.js";
import { SpoolStore } from "../src/spool.js";
import { requiredWorkerResults, type SupervisorResult, type VenueWorkerResult } from "../src/supervisor.js";
import { testConfigFromFile } from "./helpers.js";

describe("simple factual runtime", () => {
  it("defaults to the Research-First V2 capture profile", async () => {
    const v2Path = path.resolve("config", "research-first-capture-v2.json");
    expect(resolveConfigPath()).toBe(v2Path);
    expect(resolveConfigPath(v2Path)).toBe(v2Path);

    const root = await mkdtemp(path.join(tmpdir(), "runtime-config-"));
    const v2 = testConfigFromFile(resolveConfigPath(), root);
    const v2Workers = requiredWorkerResults(v2.required_lanes, v2.specialized_workers).map((worker) => `${worker.venue}|${worker.market_type}`);
    expect(v2.required_lanes).toEqual(["binance", "okx", "bybit"].flatMap((venue) => ["BTCUSDT", "ETHUSDT"].map((symbol) => `${venue}|perp|${symbol}|TRADE`)));
    expect(v2Workers).toEqual(["binance|perp", "bybit|perp", "deribit|option", "hyperliquid|state", "okx|perp"]);
    expect(v2.required_lanes.some((lane) => lane.includes("|spot|") || /^(bitget|deribit|hyperliquid)\|/.test(lane))).toBe(false);
  });

  it("rejects a hybrid trade-lane V2 configuration", async () => {
    const root = await mkdtemp(path.join(tmpdir(), "runtime-config-"));
    const hybrid = structuredClone(testConfigFromFile(path.resolve("config", "research-first-capture-v2.json"), root)) as unknown as Record<string, unknown>;
    hybrid.required_lanes = ["binance", "okx", "bybit", "bitget", "deribit"].flatMap((venue) => ["spot", "perp"].flatMap((market) => ["BTCUSDT", "ETHUSDT"].map((symbol) => `${venue}|${market}|${symbol}|TRADE`)));
    hybrid.config_identity = configIdentity(hybrid);
    expect(() => validateConfig(hybrid)).toThrow("Research-First V2");
  });

  it("uses capture-sized batches and queue watermarks", async () => {
    const config = testConfigFromFile(path.resolve("config", "research-first-capture-v2.json"), await mkdtemp(path.join(tmpdir(), "runtime-config-")));
    expect(config.partition).toMatchObject({ max_rows: 50_000, max_bytes: 32 * 1024 * 1024 });
    expect(config.queue).toEqual({ max_events: 250_000, max_bytes: 256 * 1024 * 1024, pause_ratio: 0.75, resume_ratio: 0.35 });
  });

  it("accepts connected quiet workers during preflight", () => {
    const active = worker("binance", "perp", 10);
    const quiet = worker("deribit", "spot", 0);
    const result = evaluateSimplePreflight({
      started_at: "2026-08-16T00:00:00.000Z",
      finished_at: "2026-08-16T00:02:00.000Z",
      duration_ms: 120_000,
      workers: [active, quiet],
      events: 10,
      spool_batches: [{ landing: { rows_written: 10 } } as unknown as SupervisorResult["spool_batches"][number]],
      landed_files: [{} as SupervisorResult["landed_files"][number]]
    });
    expect(result).toMatchObject({ result: "PASS", active_workers: 1, connected_no_event_workers: 1, failed_workers: 0, rows_landed: 10 });
  });

  it("bounds reconnects and recovers partial spool without a runtime database", async () => {
    const budget = new ReconnectBudget({ delays_ms: [1, 2], max_delay_ms: 2, max_restarts_per_hour: 10, cooldown_ms: 5, terminal_failures: 3 });
    expect(budget.next(0)).toEqual({ state: "RECONNECT", delay_ms: 1 });
    expect(budget.next(1)).toEqual({ state: "RECONNECT", delay_ms: 2 });
    expect(budget.next(2).state).toBe("TERMINAL_DEGRADED");

    const root = await mkdtemp(path.join(tmpdir(), "runtime-recovery-"));
    const spool = new SpoolStore(path.join(root, "spool"), 2, 10_000);
    await spool.initialize();
    const handle = await open(path.join(spool.pendingRoot, "orphan.tmp"), "w");
    await handle.write("partial");
    await handle.close();
    const recovery = await new RecoveryManager(spool).recover();
    expect(recovery).toMatchObject({ state: "RECOVERY_COMPLETE" });
    expect(recovery.removed_partials).toHaveLength(1);
  });

  it("stops only owned collector children", async () => {
    const owner = new ProcessOwner("runtime:test");
    expect(() => owner.stopExact(process.pid)).toThrow("refusing to stop unowned");
    const child = owner.spawn("test", process.execPath, ["-e", "setInterval(()=>{},1000)"], { stdio: "ignore" });
    owner.stopExact(child.owned_pid);
    await once(child.child, "exit");
    expect(owner.ownedPids()).toEqual([]);
  });
});

function worker(venue: VenueWorkerResult["venue"], marketType: VenueWorkerResult["market_type"], events: number): VenueWorkerResult {
  return {
    venue,
    market_type: marketType,
    attempts: 1,
    exit_codes: [0],
    events,
    connected: true,
    source_identity_blocked: 0,
    normalization_rejections: 0,
    subscription_acknowledgements: 1,
    subscription_channels_sent: ["trades"],
    subscription_channels_acknowledged: [],
    subscription_errors: 0,
    transport_interruptions: 0,
    connection_errors: 0,
    stop_reasons: ["max_runtime_reached"],
    terminal_state: "COMPLETED",
    session_reports: []
  };
}

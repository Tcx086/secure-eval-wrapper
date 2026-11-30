import { execFileSync } from "node:child_process";
import { access, mkdir, mkdtemp, readdir, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import { describe, expect, it } from "vitest";
import { LandingCoordinator } from "../src/landing.js";
import { ProcessOwner } from "../src/process-owner.js";
import { PythonBridge } from "../src/python-bridge.js";
import { RecoveryManager } from "../src/recovery.js";
import { SpoolStore } from "../src/spool.js";
import type { RuntimeConfig } from "../src/config.js";
import type { SourceFact } from "../src/types.js";
import { testConfig, trade } from "./helpers.js";

describe("at-least-once raw capture", () => {
  it("audits all combined native IDs, preserves distinct equal-value trades, and fails duplicate readiness", async () => {
    const runtime = await rig("combined");
    const records = (["binance", "okx", "bybit"] as const).flatMap((venue) => ["BTCUSDT", "ETHUSDT"].flatMap((symbol) => {
      const event = { ...trade(venue, 1), symbol, instrument_id: venue === "okx" ? `${symbol.slice(0, 3)}-USDT-SWAP` : symbol };
      return [event, { ...event, source_event_key: "different-native-id" }];
    }));
    const batch = await runtime.spool.finalize(records, "trades:combined", "commit:producer", "commit:runtime");
    const first = await runtime.landing.land(batch, "combined");
    const replay = await runtime.landing.land(batch, "combined-replay");
    expect(replay).toEqual(first);
    await runtime.spool.acknowledge(batch);
    const audit = () => runtime.landing.bridge.runModule("backtest.discovery.data.microstructure_trade_audit", ["--root", runtime.landing.landingRoot], "audit");
    expect(await audit()).toMatchObject({ result: "PASS", rows: 12, duplicate_native_identities: 0, invalid_files: 0 });
    const duplicate = await runtime.spool.finalize([records[0]!], "trades:combined", "commit:producer", "commit:runtime");
    await runtime.landing.land(duplicate, "duplicate");
    await runtime.spool.acknowledge(duplicate);
    expect(await audit()).toMatchObject({ result: "FAIL", rows: 13, duplicate_native_identities: 1 });
    expect(await runtime.spool.listFinalizedPending()).toEqual([]);
  }, 60_000);
  it("captures spool to Parquet and ACKs only after success", async () => {
    const runtime = await rig("basic");
    const batch = await runtime.spool.finalize([trade("okx", 1), trade("okx", 2)], "runtime:basic", "workstation:test", "runtime:test");
    const output = await runtime.landing.land(batch, "basic");
    expect(output).toMatchObject({ rows_written: 2, rows_by_lane: { "okx|perp|BTCUSDT|TRADE": 2 } });
    await runtime.landing.verify(output.files, "basic-verify");
    expect(await runtime.spool.listFinalizedPending()).toHaveLength(1);
    await runtime.spool.acknowledge(batch);
    expect(await runtime.spool.listFinalizedPending()).toHaveLength(0);
  }, 60_000);

  it("retains the durable spool when Parquet cannot progress", async () => {
    const runtime = await rig("failure");
    const batch = await runtime.spool.finalize([trade("okx", 3)], "runtime:failure", "workstation:test", "runtime:test");
    await mkdir(path.dirname(runtime.landing.landingRoot), { recursive: true });
    await writeFile(runtime.landing.landingRoot, "blocked", "utf8");
    await expect(runtime.landing.land(batch, "failure")).rejects.toThrow("raw Parquet capture failed");
    expect(await runtime.spool.listFinalizedPending()).toEqual([expect.objectContaining({ batch_id: batch.batch_id })]);
    await access(batch.path);
  }, 60_000);

  it("recovers pending spool before and after Parquet success", async () => {
    const root = await mkdtemp(path.join(tmpdir(), "raw-recovery-"));
    const before = runtimeAt(root, "before");
    const recovered = { ...trade("deribit", 4), source: "rest" as const, source_channel: "public/get_last_trades_by_instrument" };
    const neverLanded = await before.spool.finalize([recovered], "runtime:before", "workstation:test", "runtime:test");
    const restarted = runtimeAt(root, "restart-before");
    expect(await new RecoveryManager(restarted.spool).recover({ landing: restarted.landing, jobId: "restart-before" })).toMatchObject({ recovered_batches: [neverLanded.batch_id], state: "RECOVERY_COMPLETE" });

    const after = runtimeAt(root, "after");
    const ackLost = await after.spool.finalize([trade("okx", 5)], "runtime:after", "workstation:test", "runtime:test");
    const first = await after.landing.land(ackLost, "after-parquet");
    await access(path.join(after.landing.landingRoot, first.files[0]!.relative_path));
    const replayed = runtimeAt(root, "restart-after");
    expect(await new RecoveryManager(replayed.spool).recover({ landing: replayed.landing, jobId: "restart-after" })).toMatchObject({ recovered_batches: [ackLost.batch_id], state: "RECOVERY_COMPLETE" });
    expect(await replayed.spool.listFinalizedPending()).toHaveLength(0);
  }, 60_000);

  it("rejects causal violations without ACK", async () => {
    const runtime = await rig("causality");
    const event = { ...trade("okx", 6), available_time: "2026-08-14T12:00:06.009Z", received_time: "2026-08-14T12:00:06.010Z" };
    const batch = await runtime.spool.finalize([event], "runtime:causality", "workstation:test", "runtime:test");
    await expect(runtime.landing.land(batch, "causality")).rejects.toThrow("available_time must not precede received_time");
    expect(await runtime.spool.listFinalizedPending()).toHaveLength(1);
  }, 60_000);

  it("preserves duplicate and conflicting raw receptions", async () => {
    const runtime = await rig("duplicates");
    const event = trade("okx", 7);
    const batch = await runtime.spool.finalize([event, event, { ...event, price: event.price + 1 }], "runtime:duplicates", "workstation:test", "runtime:test");
    const output = await runtime.landing.land(batch, "duplicates");
    expect(output.rows_written).toBe(3);
    expect(output.files.reduce((sum, file) => sum + file.row_count, 0)).toBe(3);
  }, 60_000);

  it("captures when DuckDB and identity modules are unavailable", async () => {
    const runtime = await rig("offline-unavailable");
    const batch = await runtime.spool.finalize([trade("okx", 8)], "runtime:offline", "workstation:test", "runtime:test");
    const script = `
import sys
sys.modules["duckdb"] = None
sys.modules["backtest.discovery.data.sharded_catalog"] = None
from backtest.discovery.data.continuous_trade_spool import main
raise SystemExit(main(sys.argv[1:]))
`;
    const stdout = execFileSync(runtime.config.paths.python_path, ["-c", script, "capture", "--input", batch.path, "--landing-root", runtime.landing.landingRoot], pythonOptions(runtime.config));
    expect(JSON.parse(stdout).rows_written).toBe(1);
    const entries = await readdir(runtime.config.paths.database_root, { recursive: true });
    expect(entries.some((entry) => String(entry).endsWith(".duckdb"))).toBe(false);
  }, 60_000);

  it("round-trips every V2 source family through spool and typed Parquet", async () => {
    const runtime = await rig("v2-facts");
    const records: SourceFact[] = [
      fact("option_trade", { native_event_time: "2026-08-30T12:00:00.000Z", underlying: "BTC", expiry_time: "2026-09-25T08:00:00.000Z", strike: 100000, option_type: "call", price: 0.05, amount: 1, direction: "buy", trade_id: "trade-1", trade_sequence: 2 }),
      fact("option_instrument", { snapshot_id: "snap-1", underlying: "BTC", expiry_time: "2026-09-25T08:00:00.000Z", strike: 100000, option_type: "call", creation_time: "2026-01-01T00:00:00.000Z", active: true, instrument_state: "open", settlement_period: "month", settlement_currency: "BTC" }),
      fact("option_state", { snapshot_id: "snap-1", underlying: "BTC", expiry_time: "2026-09-25T08:00:00.000Z", strike: 100000, option_type: "call", open_interest: 2, mark_iv: 55, instrument_state: "open", mark_price: 0.04, underlying_price: 90000, underlying_index: "index_price" }),
      fact("market_state", { venue: "hyperliquid", symbol: "ETH", instrument_id: "ETH", snapshot_id: "snap-hl", funding: 0.0001, open_interest: 12, premium: 0.002, mark_price: 5000, oracle_price: 4999, mark_oracle_spread: 1 })
    ];
    const batch = await runtime.spool.finalize(records, "runtime:v2", "workstation:test", "runtime:test");
    const output = await runtime.landing.land(batch, "v2-facts");
    expect(output.rows_written).toBe(4);
    expect(new Set(output.files.map((file) => file.observation_kind))).toEqual(new Set(["OPTION_TRADE", "OPTION_INSTRUMENT", "OPTION_STATE", "MARKET_STATE"]));
    await runtime.landing.verify(output.files, "v2-facts-verify");
  }, 60_000);
});

function fact(source_family: SourceFact["source_family"], fields: Partial<SourceFact>): SourceFact {
  const option = source_family !== "market_state";
  return {
    schema_version: "workstation-source-fact-v2", source_family, venue: option ? "deribit" : "hyperliquid", symbol: "BTC", instrument_id: option ? "BTC-25SEP26-100000-C" : "BTC",
    source: source_family === "option_trade" ? "websocket" : "rest", source_channel: source_family, source_event_key: `${source_family}-1`, received_time: "2026-08-30T12:00:08.000Z", available_time: "2026-08-30T12:00:08.010Z", ...fields
  };
}

async function rig(name: string) {
  return runtimeAt(await mkdtemp(path.join(tmpdir(), `raw-${name}-`)), name);
}

function runtimeAt(root: string, name: string): { config: RuntimeConfig; spool: SpoolStore; landing: LandingCoordinator } {
  const config = testConfig(root);
  const spool = new SpoolStore(path.join(config.paths.state_root, "raw-spool-v1"), config.spool.max_batches, config.spool.max_bytes);
  const owner = new ProcessOwner(`runtime:${name}`);
  return { config, spool, landing: new LandingCoordinator(config, new PythonBridge(config, owner)) };
}

function pythonOptions(config: RuntimeConfig) {
  const env: NodeJS.ProcessEnv = { ...process.env, PYTHONPATH: path.dirname(config.paths.backtest_root), PYTHONNOUSERSITE: "1", PYTHONDONTWRITEBYTECODE: "1" };
  delete env.PYTHONHOME;
  return { cwd: path.dirname(config.paths.backtest_root), env, encoding: "utf8" as const, maxBuffer: 4 * 1024 * 1024 };
}

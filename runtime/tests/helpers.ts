import path from "node:path";
import { execFileSync } from "node:child_process";
import { existsSync, readFileSync } from "node:fs";
import { configIdentity, validateConfig, type RuntimeConfig } from "../src/config.js";
import { loadL2Config, type L2CaptureConfig } from "../src/l2-config.js";
import type { NormalizedPublicTrade, Venue } from "../src/types.js";

export function testConfig(root: string): RuntimeConfig {
  const paths = testPaths(root);
  const raw: Record<string, unknown> = {
    runtime_schema_version: "runtime-config-v3",
    config_identity: "",
    venues: ["binance", "hyperliquid", "okx", "bybit", "bitget", "deribit"],
    symbols: ["BTC", "ETH"],
    partition: { window_minutes: 15, max_rows: 5000, max_bytes: 8388608 },
    queue: { max_events: 1000, max_bytes: 8388608, pause_ratio: 0.75, resume_ratio: 0.35 },
    spool: { max_batches: 32, max_bytes: 67108864 },
    reconnect: { delays_ms: [1, 2, 5], max_delay_ms: 5, max_restarts_per_hour: 12, cooldown_ms: 10, terminal_failures: 4 },
    restart: { max_factual_gap_ms: 60_000 },
    specialized_workers: ["deribit|option", "hyperliquid|state"],
    specialized: { deribit_option_state_interval_ms: 300_000, hyperliquid_state_interval_ms: 60_000, request_timeout_ms: 15_000 },
    required_lanes: ["binance", "okx", "bybit"].flatMap((venue) => ["BTCUSDT", "ETHUSDT"].map((symbol) => `${venue}|perp|${symbol}|TRADE`)),
    paths,
    disk: { minimum_free_bytes: 1 },
    metadata: { runtime_identity: "runtime:test", workstation_identity: "workstation:test" }
  };
  raw.config_identity = configIdentity(raw);
  return raw as unknown as RuntimeConfig;
}

export function testConfigFromFile(file: string, root: string): RuntimeConfig {
  const raw = JSON.parse(readFileSync(file, "utf8")) as Record<string, unknown>;
  if (raw.config_identity !== configIdentity(raw)) throw new Error(`${file} stored config_identity mismatch`);
  const clone = structuredClone(raw);
  clone.paths = testPaths(root);
  clone.config_identity = configIdentity(clone);
  return validateConfig(clone);
}

export async function testL2Config(root: string): Promise<L2CaptureConfig> {
  const clone = structuredClone(await loadL2Config(path.resolve("config/l2-research-capture-v1.json")));
  const { database_root, ...paths } = testPaths(root);
  clone.paths = { ...paths, dataset_root: database_root };
  clone.config_identity = configIdentity({ ...clone });
  return clone;
}

function testPaths(root: string): RuntimeConfig["paths"] {
  const siblingWorkspace = path.resolve(process.cwd(), "..");
  const reviewBacktest = path.resolve(process.cwd(), "..", "r1-test-import");
  const backtestRoot = [path.join(siblingWorkspace, "backtest"), path.join(reviewBacktest, "backtest")]
    .find((candidate) => existsSync(path.join(candidate, "__init__.py")));
  if (!backtestRoot) throw new Error("Runtime tests require the Backtest package beside Runtime");
  return {
    database_root: path.join(root, "database"),
    state_root: path.join(root, "state"),
    backtest_root: backtestRoot,
    workstation_root: path.join(siblingWorkspace, "workstation"),
    node_path: process.execPath,
    python_path: testPythonPath()
  };
}

function testPythonPath(): string {
  const override = process.env.RUNTIME_TEST_PYTHON;
  if (override !== undefined) {
    if (!path.isAbsolute(override) || !existsSync(override)) throw new Error("RUNTIME_TEST_PYTHON must be an absolute existing executable");
    return override;
  }
  const active = execFileSync("python", ["-c", "import sys; print(sys.executable)"], { encoding: "utf8" }).trim();
  if (!path.isAbsolute(active) || !existsSync(active)) throw new Error("Activate Python or set RUNTIME_TEST_PYTHON");
  return active;
}

export function trade(venue: Venue = "okx", index = 0, symbol = "BTCUSDT"): NormalizedPublicTrade {
  const second = String(index % 60).padStart(2, "0");
  return {
    schema_version: "workstation-normalized-public-trade-v1", venue, market_type: "perp", symbol,
    instrument_id: venue === "deribit" ? `${symbol.startsWith("BTC") ? "BTC" : "ETH"}-PERPETUAL` : symbol,
    source: "websocket", source_channel: "trades", source_event_key: `${venue}-${symbol}-${index}`, source_sequence: index + 1,
    exchange_event_time: `2026-08-14T12:00:${second}.000Z`, received_time: `2026-08-14T12:00:${second}.010Z`, available_time: `2026-08-14T12:00:${second}.011Z`,
    timing_provenance: "OBSERVED_LIVE", side: index % 2 ? "sell" : "buy", price: 60_000 + index, size: 1
  };
}

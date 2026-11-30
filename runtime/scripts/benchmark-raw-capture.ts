import { mkdir } from "node:fs/promises";
import path from "node:path";
import { loadConfig } from "../src/config.js";
import { LandingCoordinator } from "../src/landing.js";
import { ProcessOwner } from "../src/process-owner.js";
import { PythonBridge } from "../src/python-bridge.js";
import { SpoolStore } from "../src/spool.js";
import type { NormalizedPublicTrade, PublicMarketType, Venue } from "../src/types.js";

const LANES = (["binance", "okx", "bybit"] as Venue[])
  .flatMap((venue) => ["BTCUSDT", "ETHUSDT"].map((symbol) => ({ venue, market: "perp" as PublicMarketType, symbol })));

const args = new Map(process.argv.slice(2).map((value, index, values) => [value, values[index + 1]]));
if (!args.has("--work-root")) throw new Error("--work-root is required");
const workRoot = path.resolve(args.get("--work-root")!);
const rows = Number(args.get("--rows") ?? "50000");
if (!Number.isSafeInteger(rows) || rows <= 0 || rows > 100_000) throw new Error("invalid --rows");
await mkdir(workRoot, { recursive: true });

const capture = await loadConfig(path.resolve("config", "research-first-capture-v2.json"));
const config = {
  ...capture,
  paths: {
    ...capture.paths,
    database_root: path.join(workRoot, "database"),
    state_root: path.join(workRoot, "state"),
    backtest_root: path.resolve("..", "backtest")
  },
  disk: { minimum_free_bytes: 1 }
};
const owner = new ProcessOwner("benchmark:raw-capture");
const spool = new SpoolStore(path.join(config.paths.state_root, "raw-spool-v1"), config.spool.max_batches, config.spool.max_bytes);
const landing = new LandingCoordinator(config, new PythonBridge(config, owner));
const records = Array.from({ length: rows }, (_, index) => event(index));

try {
  const spoolStarted = performance.now();
  const batch = await spool.finalize(records, "benchmark:raw-capture", "workstation:benchmark", "runtime:benchmark");
  const spoolPersisted = performance.now();
  const output = await landing.land(batch, "benchmark-raw-capture");
  const parquetWritten = performance.now();
  await landing.verify(output.files, "benchmark-raw-capture-readback");
  const readbackVerified = performance.now();
  await spool.acknowledge(batch);
  const acknowledged = performance.now();
  const landingMs = parquetWritten - spoolPersisted;
  const result = {
    rows: output.rows_written,
    spool_persist_latency_ms: rounded(spoolPersisted - spoolStarted),
    parquet_only_50k_landing_latency_ms: rounded(landingMs),
    readback_verification_latency_ms: rounded(readbackVerified - parquetWritten),
    rows_per_second: rounded(output.rows_written * 1000 / landingMs),
    spool_ack_latency_ms: rounded(acknowledged - spoolPersisted),
    ack_delete_latency_ms: rounded(acknowledged - readbackVerified),
    parquet_files: output.files.length,
    final_spool_depth: (await spool.listFinalizedPending()).length,
    causal_violations: records.filter((record) => Date.parse(record.available_time) < Date.parse(record.received_time)).length,
    gate_1000_rows_per_second: output.rows_written * 1000 / landingMs >= 1_000,
    work_root: workRoot
  };
  process.stdout.write(`${JSON.stringify(result)}\n`);
} finally {
  owner.stopAllOwned();
}

function event(index: number): NormalizedPublicTrade {
  const base = Date.parse("2026-08-21T00:00:00.000Z") + index;
  const { venue, market, symbol } = LANES[index % LANES.length]!;
  return {
    schema_version: "workstation-normalized-public-trade-v1",
    venue,
    market_type: market,
    symbol,
    instrument_id: venue === "deribit" ? `${symbol.slice(0, 3)}-PERPETUAL` : symbol,
    source: "websocket",
    source_channel: "trades",
    source_event_key: `benchmark-${venue}-${market}-${index}`,
    source_sequence: index,
    source_ordinal: index,
    exchange_event_time: new Date(base).toISOString(),
    received_time: new Date(base + 10).toISOString(),
    available_time: new Date(base + 11).toISOString(),
    timing_provenance: "OBSERVED_LIVE",
    side: index % 2 ? "sell" : "buy",
    price: 60_000 + index % 100,
    size: 1
  };
}

function rounded(value: number): number { return Math.round(value * 1000) / 1000; }

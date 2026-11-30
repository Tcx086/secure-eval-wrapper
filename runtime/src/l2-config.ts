import { readFile } from "node:fs/promises";
import path from "node:path";
import { configIdentity } from "./config.js";
import type { L2Venue } from "./l2-persistence.js";

export interface L2CaptureConfig {
  runtime_schema_version: "l2-runtime-config-v1";
  config_identity: string;
  profile_name: "l2-research-capture-v1";
  venues: L2Venue[];
  symbols: ["BTCUSDT", "ETHUSDT"];
  capture: { batch_interval_ms: number; max_batch_rows: number; checkpoint_interval_ms: 30_000 };
  spool: { max_batches: number; max_bytes: number; degraded_bytes: number; failed_bytes: number; degraded_age_ms: number; failed_age_ms: number };
  compaction: { target_bytes: number; target_rows: number; interval_ms: number };
  storage?: { minimum_free_bytes: number };
  paths: { state_root: string; dataset_root: string; backtest_root: string; workstation_root: string; node_path: string; python_path: string };
}

export async function loadL2Config(file: string): Promise<L2CaptureConfig> {
  const raw = JSON.parse(await readFile(path.resolve(file), "utf8")) as Record<string, unknown>;
  if (raw.runtime_schema_version !== "l2-runtime-config-v1" || raw.profile_name !== "l2-research-capture-v1") throw new Error("invalid L2 profile");
  if (raw.config_identity !== configIdentity(raw)) throw new Error("L2 config_identity mismatch");
  const config = raw as unknown as L2CaptureConfig;
  if (JSON.stringify(config.venues) !== JSON.stringify(["binance", "okx", "bybit"])) throw new Error("L2 profile must use three venue workers");
  if (JSON.stringify(config.symbols) !== JSON.stringify(["BTCUSDT", "ETHUSDT"])) throw new Error("L2 profile must use BTC and ETH");
  for (const [name, value] of Object.entries(config.paths)) if (!path.isAbsolute(value) && !path.win32.isAbsolute(value)) throw new Error(`paths.${name} must be absolute`);
  for (const [group, values] of Object.entries({ capture: config.capture, spool: config.spool, compaction: config.compaction })) {
    for (const [name, value] of Object.entries(values)) if (!Number.isSafeInteger(value) || value < 1) throw new Error(`${group}.${name} must be a positive integer`);
  }
  if (config.storage && (!Number.isSafeInteger(config.storage.minimum_free_bytes) || config.storage.minimum_free_bytes < 1)) throw new Error("invalid storage safety floor");
  if (config.capture.checkpoint_interval_ms !== 30_000) throw new Error("checkpoint cadence must be 30000ms");
  if (!(config.spool.degraded_bytes < config.spool.failed_bytes && config.spool.failed_bytes <= config.spool.max_bytes)) throw new Error("invalid spool byte thresholds");
  if (!(config.spool.degraded_age_ms < config.spool.failed_age_ms)) throw new Error("invalid spool age thresholds");
  return config;
}

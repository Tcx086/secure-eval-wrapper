import { readFile } from "node:fs/promises";
import path from "node:path";
import { canonicalJson, sha256 } from "./identity.js";
import { SYMBOLS, VENUES, type Venue } from "./types.js";

export interface RuntimeConfig {
  runtime_schema_version: "runtime-config-v3";
  config_identity: string;
  venues: Venue[];
  symbols: string[];
  partition: { window_minutes: number; max_rows: number; max_bytes: number };
  queue: { max_events: number; max_bytes: number; pause_ratio: number; resume_ratio: number };
  spool: { max_batches: number; max_bytes: number };
  reconnect: { delays_ms: number[]; max_delay_ms: number; max_restarts_per_hour: number; cooldown_ms: number; terminal_failures: number };
  restart: { max_factual_gap_ms: number };
  specialized_workers: Array<"deribit|option" | "hyperliquid|state">;
  specialized?: { deribit_option_state_interval_ms: number; hyperliquid_state_interval_ms: number; request_timeout_ms: number };
  required_lanes: string[];
  paths: { database_root: string; state_root: string; backtest_root: string; workstation_root: string; node_path: string; python_path: string };
  disk: { minimum_free_bytes: number };
  metadata: { runtime_identity: string; workstation_identity: string };
}

export async function loadConfig(file: string, paths?: RuntimeConfig["paths"]): Promise<RuntimeConfig> {
  const raw = JSON.parse(await readFile(file, "utf8"));
  if (!paths) return validateConfig(raw);
  // Verify the committed profile before relocating operational paths. Preserve
  // its source identity, as the existing V2 path relocation does after loading.
  if (raw.config_identity !== configIdentity(raw)) throw new Error("config_identity mismatch");
  const relocated = { ...raw, paths };
  const config = validateConfig({ ...relocated, config_identity: configIdentity(relocated) });
  return { ...config, config_identity: raw.config_identity };
}

export function resolveConfigPath(file?: string): string {
  return path.resolve(file ?? path.join("config", "research-first-capture-v2.json"));
}

export function validateConfig(raw: unknown): RuntimeConfig {
  const config = object(raw, "config");
  const baseKeys = ["runtime_schema_version", "config_identity", "venues", "symbols", "partition", "queue", "spool", "reconnect", "restart", "required_lanes", "paths", "disk", "metadata"];
  const hasSpecialized = "specialized_workers" in config || "specialized" in config;
  exactKeys(config, [...baseKeys, ...(hasSpecialized ? ["specialized_workers", "specialized"] : [])], "config");
  if (config.runtime_schema_version !== "runtime-config-v3") throw new Error("invalid runtime_schema_version");
  const venues = strings(config.venues, "venues") as Venue[];
  const symbols = strings(config.symbols, "symbols");
  if (canonicalJson([...venues].sort()) !== canonicalJson([...VENUES].sort())) throw new Error("venues must be the factual six-venue universe");
  if (canonicalJson([...symbols].sort()) !== canonicalJson([...SYMBOLS].sort())) throw new Error("symbols must be BTC and ETH");
  const partition = numbers(config.partition, ["window_minutes", "max_rows", "max_bytes"], "partition");
  if (![15, 60].includes(partition.window_minutes!)) throw new Error("invalid partition window");
  const queue = object(config.queue, "queue");
  exactKeys(queue, ["max_events", "max_bytes", "pause_ratio", "resume_ratio"], "queue");
  positive(queue.max_events, "queue.max_events");
  positive(queue.max_bytes, "queue.max_bytes");
  if (typeof queue.pause_ratio !== "number" || typeof queue.resume_ratio !== "number" || queue.resume_ratio <= 0 || queue.pause_ratio >= 1 || queue.resume_ratio >= queue.pause_ratio) throw new Error("invalid queue watermarks");
  const spool = numbers(config.spool, ["max_batches", "max_bytes"], "spool");
  const reconnect = object(config.reconnect, "reconnect");
  exactKeys(reconnect, ["delays_ms", "max_delay_ms", "max_restarts_per_hour", "cooldown_ms", "terminal_failures"], "reconnect");
  const delays = numbersArray(reconnect.delays_ms, "reconnect.delays_ms");
  if (!delays.length || delays.some((value) => value <= 0)) throw new Error("invalid reconnect delays");
  for (const key of ["max_delay_ms", "max_restarts_per_hour", "cooldown_ms", "terminal_failures"]) positive(reconnect[key], `reconnect.${key}`);
  const restart = numbers(config.restart, ["max_factual_gap_ms"], "restart");
  const specializedWorkers = hasSpecialized ? strings(config.specialized_workers, "specialized_workers") : [];
  const expectedSpecializedWorkers = ["deribit|option", "hyperliquid|state"];
  if (hasSpecialized && canonicalJson([...specializedWorkers].sort()) !== canonicalJson(expectedSpecializedWorkers)) throw new Error("specialized_workers must explicitly enable the exact V2 specialized topology");
  if (hasSpecialized) numbers(config.specialized, ["deribit_option_state_interval_ms", "hyperliquid_state_interval_ms", "request_timeout_ms"], "specialized");
  const requiredLanes = strings(config.required_lanes, "required_lanes");
  const expectedLanes = (hasSpecialized
    ? ["binance", "okx", "bybit"].flatMap((venue) => symbols.map((symbol) => `${venue}|perp|${symbol}USDT|TRADE`))
    : VENUES.flatMap((venue) => ["perp", ...(venue === "hyperliquid" ? [] : ["spot"])].flatMap((market) => symbols.map((symbol) => `${venue}|${market}|${symbol}USDT|TRADE`)))
  ).sort();
  if (canonicalJson([...requiredLanes].sort()) !== canonicalJson(expectedLanes)) throw new Error(`required_lanes must be the exact ${hasSpecialized ? "Research-First V2" : "generic trade-only"} topology`);
  const paths = object(config.paths, "paths");
  exactKeys(paths, ["database_root", "state_root", "backtest_root", "workstation_root", "node_path", "python_path"], "paths");
  for (const [key, value] of Object.entries(paths)) if (typeof value !== "string" || !path.isAbsolute(value)) throw new Error(`paths.${key} must be absolute`);
  const disk = numbers(config.disk, ["minimum_free_bytes"], "disk");
  const metadata = object(config.metadata, "metadata");
  exactKeys(metadata, ["runtime_identity", "workstation_identity"], "metadata");
  if (Object.values(metadata).some((value) => typeof value !== "string" || !value)) throw new Error("metadata identities must be text");
  if (config.config_identity !== configIdentity(config)) throw new Error("config_identity mismatch");
  return { ...config, specialized_workers: specializedWorkers } as unknown as RuntimeConfig;
}

export function configIdentity(config: Record<string, unknown>): string {
  const { config_identity: _ignored, ...semantic } = config;
  return `config:${sha256(canonicalJson(semantic))}`;
}

function object(value: unknown, field: string): Record<string, unknown> {
  if (value === null || typeof value !== "object" || Array.isArray(value)) throw new Error(`${field} must be an object`);
  return value as Record<string, unknown>;
}

function exactKeys(value: Record<string, unknown>, keys: string[], field: string): void {
  if (Object.keys(value).length !== keys.length || Object.keys(value).some((key) => !keys.includes(key))) throw new Error(`${field} has unknown or missing fields`);
}

function strings(value: unknown, field: string): string[] {
  if (!Array.isArray(value) || value.some((item) => typeof item !== "string" || !item)) throw new Error(`${field} must be a text array`);
  return value;
}

function numbers(value: unknown, keys: string[], field: string): Record<string, number> {
  const result = object(value, field);
  exactKeys(result, keys, field);
  for (const key of keys) positive(result[key], `${field}.${key}`);
  return result as Record<string, number>;
}

function numbersArray(value: unknown, field: string): number[] {
  if (!Array.isArray(value) || value.some((item) => !Number.isSafeInteger(item))) throw new Error(`${field} must be an integer array`);
  return value;
}

function positive(value: unknown, field: string): number {
  if (!Number.isSafeInteger(value) || Number(value) <= 0) throw new Error(`${field} must be a positive integer`);
  return Number(value);
}

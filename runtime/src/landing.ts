import path from "node:path";
import type { RuntimeConfig } from "./config.js";
import { PythonBridge } from "./python-bridge.js";
import type { SpoolBatch } from "./spool.js";

export interface RawCapturedFile {
  relative_path: string;
  sha256: string;
  byte_size: number;
  row_count: number;
  venue: string;
  market_type: string;
  symbol: string;
  observation_kind: string;
  min_exchange_event_time: string | null;
  max_exchange_event_time: string | null;
  min_available_time: string;
  max_available_time: string;
}

export interface LandingOutput {
  schema_version: "raw-capture-landing-output-v1";
  spool_batch_id: string;
  spool_sha256: string;
  rows_written: number;
  rows_by_lane: Record<string, number>;
  watermarks_by_lane: Record<string, {
    min_available_time: string;
    max_available_time: string;
    max_exchange_event_time?: string;
  }>;
  files: RawCapturedFile[];
}

export class LandingCoordinator {
  readonly landingRoot: string;

  constructor(readonly config: RuntimeConfig, readonly bridge: PythonBridge, landingRoot?: string) {
    this.landingRoot = landingRoot ?? path.join(config.paths.database_root, "microstructure", "raw-capture-v1");
  }

  async land(batch: SpoolBatch, jobId: string): Promise<LandingOutput> {
    if (batch.path.endsWith(".tmp")) throw new Error("temporary spool is not authoritative");
    const output = await this.bridge.run([
      "capture", "--input", batch.path, "--landing-root", this.landingRoot
    ], jobId, 120_000, "raw Parquet capture");
    validateLandingOutput(output, batch);
    return output as unknown as LandingOutput;
  }

  async verify(files: RawCapturedFile[], jobId: string): Promise<void> {
    if (!files.length) return;
    const output = await this.bridge.run([
      "verify-capture-files",
      ...files.flatMap((file) => ["--relative-path", file.relative_path]),
      "--landing-root", this.landingRoot
    ], jobId, 600_000, "raw Parquet verification");
    const rows = files.reduce((sum, file) => sum + file.row_count, 0);
    if (output.verified_files !== files.length || output.verified_rows !== rows) throw new Error("raw Parquet verification count mismatch");
  }
}

export function validateLandingOutput(output: Record<string, unknown>, batch: SpoolBatch): void {
  exactKeys(output, ["schema_version", "spool_batch_id", "spool_sha256", "rows_written", "rows_by_lane", "watermarks_by_lane", "files"], "raw landing output");
  if (output.schema_version !== "raw-capture-landing-output-v1") throw new Error("raw landing output schema is invalid");
  if (output.spool_batch_id !== batch.batch_id || output.spool_sha256 !== batch.sha256) throw new Error("raw landing did not attest the requested spool");
  if (output.rows_written !== batch.rows) throw new Error("raw landing row count does not match spool");
  if (!isCountMap(output.rows_by_lane) || !isWatermarkMap(output.watermarks_by_lane)) throw new Error("raw landing lane summary is invalid");
  if (Object.keys(output.rows_by_lane).sort().join("\n") !== Object.keys(output.watermarks_by_lane).sort().join("\n")) throw new Error("raw landing lane counts and watermarks disagree");
  if (!Array.isArray(output.files) || output.files.length === 0) throw new Error("raw landing returned no Parquet files");
  for (const value of output.files) validateFile(value);
  const fileRows = (output.files as RawCapturedFile[]).reduce((sum, file) => sum + file.row_count, 0);
  const laneRows = Object.values(output.rows_by_lane).reduce((sum, rows) => sum + rows, 0);
  if (fileRows !== batch.rows || laneRows !== batch.rows) throw new Error("raw landing files do not contain every spooled row");
}

function validateFile(value: unknown): asserts value is RawCapturedFile {
  if (value === null || typeof value !== "object" || Array.isArray(value)) throw new Error("raw landing file metadata is invalid");
  const file = value as Record<string, unknown>;
  exactKeys(file, ["relative_path", "sha256", "byte_size", "row_count", "venue", "market_type", "symbol", "observation_kind", "min_exchange_event_time", "max_exchange_event_time", "min_available_time", "max_available_time"], "raw landing file");
  if (
    typeof file.relative_path !== "string" || path.isAbsolute(file.relative_path) || file.relative_path.split(/[\\/]/u).includes("..") || file.relative_path.endsWith(".tmp")
    || typeof file.sha256 !== "string" || !/^[0-9a-f]{64}$/u.test(file.sha256)
    || !Number.isSafeInteger(file.byte_size) || Number(file.byte_size) <= 0
    || !Number.isSafeInteger(file.row_count) || Number(file.row_count) <= 0
    || [file.venue, file.market_type, file.symbol].some((item) => typeof item !== "string" || item.length === 0)
    || typeof file.observation_kind !== "string" || file.observation_kind.length === 0
    || [file.min_available_time, file.max_available_time].some((item) => typeof item !== "string" || !Number.isFinite(Date.parse(item)))
    || !((file.min_exchange_event_time === null && file.max_exchange_event_time === null) || (typeof file.min_exchange_event_time === "string" && typeof file.max_exchange_event_time === "string" && Number.isFinite(Date.parse(file.min_exchange_event_time)) && Number.isFinite(Date.parse(file.max_exchange_event_time)) && Date.parse(file.min_exchange_event_time) <= Date.parse(file.max_exchange_event_time)))
    || Date.parse(file.min_available_time as string) > Date.parse(file.max_available_time as string)
  ) throw new Error("raw landing file metadata is invalid");
}

function isCountMap(value: unknown): value is Record<string, number> {
  return value !== null && typeof value === "object" && !Array.isArray(value)
    && Object.entries(value).every(([lane, count]) => lane.split("|").length === 4 && Number.isSafeInteger(count) && count > 0);
}

function isWatermarkMap(value: unknown): value is LandingOutput["watermarks_by_lane"] {
  return value !== null && typeof value === "object" && !Array.isArray(value)
    && Object.entries(value).every(([lane, item]) => {
      if (lane.split("|").length !== 4 || item === null || typeof item !== "object" || Array.isArray(item)) return false;
      const watermark = item as Record<string, unknown>;
      return Object.keys(watermark).every((key) => ["max_available_time", "max_exchange_event_time", "min_available_time"].includes(key))
        && typeof watermark.min_available_time === "string" && typeof watermark.max_available_time === "string"
        && [watermark.min_available_time, watermark.max_available_time, watermark.max_exchange_event_time].filter((time) => time !== undefined).every((time) => typeof time === "string" && Number.isFinite(Date.parse(time)))
        && Date.parse(watermark.min_available_time as string) <= Date.parse(watermark.max_available_time as string);
    });
}

function exactKeys(value: Record<string, unknown>, keys: string[], label: string): void {
  const observed = Object.keys(value).sort();
  const expected = [...keys].sort();
  if (observed.join("\n") !== expected.join("\n")) throw new Error(`${label} has unknown or missing fields`);
}

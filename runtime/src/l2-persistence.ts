import { createHash } from "node:crypto";
import { mkdir, readFile, readdir, stat, unlink } from "node:fs/promises";
import path from "node:path";
import { setTimeout as delay } from "node:timers/promises";
import { atomicWriteJson, readJson, verifyFile } from "./fs-safe.js";
import { canonicalJson, sha256 } from "./identity.js";
import { PythonBridge } from "./python-bridge.js";
import { IndependentCompactionRunner, type L2CompactionResult } from "./l2-compaction-runner.js";
import { PersistentL2Writer, type L2WriterState } from "./l2-persistent-writer.js";

export type L2Venue = "binance" | "okx" | "bybit";
export type L2MarketType = "perpetual" | "spot";
export type L2ControlEventType = "CONNECT" | "DISCONNECT" | "BOOTSTRAP_START" | "BOOTSTRAP_COMPLETE" | "RESYNC_START" | "RESYNC_COMPLETE";

export interface ExactL2FrameRecord {
  schema_version: "exact-l2-frame-v1";
  source_frame_id: string;
  fact_content_hash: string;
  venue: L2Venue;
  market_type: L2MarketType;
  symbol: string;
  venue_symbol: string;
  source: "websocket" | "rest";
  event_type: "snapshot" | "delta";
  cycle_id: string;
  stream_ordinal: string;
  local_frame_ordinal: string;
  exchange_event_time_native: string;
  exchange_event_time_unit: "ms" | "us" | "ns";
  received_time: number;
  available_time: number;
  first_update_id: string | null;
  final_update_id: string | null;
  previous_final_update_id: string | null;
  last_update_id: string | null;
  seq_id: string | null;
  prev_seq_id: string | null;
  deprecated_checksum: string | null;
  update_id: string | null;
  cross_sequence: string | null;
  bid_prices: string[];
  bid_sizes: string[];
  ask_prices: string[];
  ask_sizes: string[];
}

export interface L2ControlRecord {
  schema_version: "l2-control-event-v1";
  control_event_id: string;
  venue: L2Venue;
  market_type: L2MarketType;
  symbol: string;
  venue_symbol: string;
  cycle_id: string;
  stream_ordinal: string;
  event_type: L2ControlEventType;
  observed_time: number;
  reason_code: string | null;
  related_source_frame_id: string | null;
  applied_through_source_frame_id: string | null;
}

export interface L2CheckpointRecord {
  derivation_version: "trusted-l2-checkpoint-v1";
  venue: L2Venue;
  market_type: L2MarketType;
  symbol: string;
  venue_symbol: string;
  cycle_id: string;
  checkpoint_time: number;
  source_frame_id: string;
  source_fact_content_hash: string;
  source_stream_ordinal: string;
  latest_received_time: number;
  latest_available_time: number;
  native_sequence_watermark: string;
  book_content_hash: string;
  bid_prices: string[];
  bid_sizes: string[];
  ask_prices: string[];
  ask_sizes: string[];
}

export type L2AuthoritativeRecord = ExactL2FrameRecord | L2ControlRecord;

export interface L2SpoolDocument {
  schema_version: "l2-durable-spool-batch-v1";
  batch_id: string;
  created_at: number;
  row_count: number;
  records: L2AuthoritativeRecord[];
  checkpoints: L2CheckpointRecord[];
}

export interface L2SpoolBatch {
  batch_id: string;
  path: string;
  sha256: string;
  bytes: number;
  rows: number;
  durable_latency_us: number;
  created_at: number;
}

export interface L2LandingOutput {
  schema_version: "l2-parquet-landing-output-v1";
  batch_id: string;
  spool_sha256: string;
  rows_written: number;
  files: Array<{ relative_path: string; sha256: string; byte_size: number; row_count: number; dataset: "frames" | "controls" | "checkpoints" }>;
  commit_marker: string;
  commit_marker_sha256: string;
}

export type L2FaultPoint = "before_spool_durable" | "after_spool_durable" | "after_commit_marker_before_spool_delete";

const U64_MAX = (1n << 64n) - 1n;

export function lengthPrefixedSha256(domain: string, fields: ReadonlyArray<readonly [string, unknown]>): string {
  const hash = createHash("sha256");
  add(hash, domain);
  for (const [name, value] of fields) {
    add(hash, name);
    add(hash, canonicalJson(value));
  }
  return hash.digest("hex");
}

export function factContentHash(frame: Omit<ExactL2FrameRecord, "fact_content_hash" | "source_frame_id">): string {
  return lengthPrefixedSha256("microstructure.exact-l2-fact.v1", [
    ["venue", frame.venue], ["market_type", frame.market_type], ["symbol", frame.symbol], ["venue_symbol", frame.venue_symbol],
    ["source", frame.source], ["event_type", frame.event_type], ["exchange_event_time_native", frame.exchange_event_time_native],
    ["exchange_event_time_unit", frame.exchange_event_time_unit], ["first_update_id", frame.first_update_id], ["final_update_id", frame.final_update_id],
    ["previous_final_update_id", frame.previous_final_update_id], ["last_update_id", frame.last_update_id], ["seq_id", frame.seq_id],
    ["prev_seq_id", frame.prev_seq_id], ["deprecated_checksum", frame.deprecated_checksum], ["update_id", frame.update_id],
    ["cross_sequence", frame.cross_sequence], ["bid_prices", frame.bid_prices], ["bid_sizes", frame.bid_sizes],
    ["ask_prices", frame.ask_prices], ["ask_sizes", frame.ask_sizes]
  ]);
}

export function sourceFrameId(frame: Omit<ExactL2FrameRecord, "source_frame_id">): string {
  return lengthPrefixedSha256("microstructure.exact-l2-captured-occurrence.v1", [
    ["venue", frame.venue], ["market_type", frame.market_type], ["venue_symbol", frame.venue_symbol], ["source", frame.source],
    ["event_type", frame.event_type], ["cycle_id", frame.cycle_id], ["stream_ordinal", frame.stream_ordinal],
    ["local_frame_ordinal", frame.local_frame_ordinal], ["received_time", frame.received_time], ["available_time", frame.available_time],
    ["fact_content_hash", frame.fact_content_hash]
  ]);
}

export function makeFrame(input: Omit<ExactL2FrameRecord, "schema_version" | "fact_content_hash" | "source_frame_id">): ExactL2FrameRecord {
  const base = { schema_version: "exact-l2-frame-v1" as const, ...input };
  validateFrameBase(base);
  const fact_content_hash = factContentHash(base);
  const frame = { ...base, fact_content_hash, source_frame_id: "" };
  return { ...frame, source_frame_id: sourceFrameId(frame) };
}

export function makeControl(input: Omit<L2ControlRecord, "schema_version" | "control_event_id">): L2ControlRecord {
  validateUnsigned(input.stream_ordinal, "stream_ordinal");
  validateMillis(input.observed_time, "observed_time");
  const control_event_id = lengthPrefixedSha256("microstructure.l2-control-event.v1", [
    ["venue", input.venue], ["market_type", input.market_type], ["symbol", input.symbol], ["venue_symbol", input.venue_symbol],
    ["cycle_id", input.cycle_id], ["stream_ordinal", input.stream_ordinal], ["event_type", input.event_type],
    ["observed_time", input.observed_time], ["reason_code", input.reason_code], ["related_source_frame_id", input.related_source_frame_id],
    ["applied_through_source_frame_id", input.applied_through_source_frame_id]
  ]);
  return { schema_version: "l2-control-event-v1", control_event_id, ...input };
}

export function makeCheckpoint(input: Omit<L2CheckpointRecord, "derivation_version" | "book_content_hash">, trust: string): L2CheckpointRecord | null {
  if (trust !== "LIVE") return null;
  const book_content_hash = lengthPrefixedSha256("microstructure.trusted-l2-book.v1", [
    ["bid_prices", input.bid_prices], ["bid_sizes", input.bid_sizes], ["ask_prices", input.ask_prices], ["ask_sizes", input.ask_sizes]
  ]);
  return { derivation_version: "trusted-l2-checkpoint-v1", ...input, book_content_hash };
}

export class L2CheckpointCadence {
  private readonly emittedAt = new Map<string, number>();
  constructor(readonly intervalMs = 30_000) {}

  due(checkpoint: L2CheckpointRecord | null): boolean {
    if (!checkpoint) return false;
    const key = `${checkpoint.venue}|${checkpoint.venue_symbol}|${checkpoint.cycle_id}`;
    const previous = this.emittedAt.get(key);
    if (previous !== undefined && checkpoint.checkpoint_time - previous < this.intervalMs) return false;
    this.emittedAt.set(key, checkpoint.checkpoint_time);
    return true;
  }
}

export class L2SpoolStore {
  readonly pendingRoot: string;
  readonly commitRoot: string;
  readonly observation = { transient_ENOENT: 0, transient_EPERM: 0, transient_EBUSY: 0, bounded_retry_successes: 0, concurrent_ack_disappearance: 0, persistent_filesystem_failures: 0 };

  constructor(readonly root: string, readonly maxBatches = 1_000, readonly maxBytes = 4 * 1024 ** 3) {
    this.pendingRoot = path.join(root, "pending");
    this.commitRoot = path.join(root, "commits");
  }

  async initialize(): Promise<void> {
    await Promise.all([mkdir(this.pendingRoot, { recursive: true }), mkdir(this.commitRoot, { recursive: true })]);
  }

  async finalize(records: L2AuthoritativeRecord[], checkpoints: L2CheckpointRecord[] = [], createdAt = Date.now(), faultHook?: (point: L2FaultPoint) => void): Promise<L2SpoolBatch> {
    if (!records.length) throw new Error("cannot durably spool an empty L2 batch");
    const started = process.hrtime.bigint();
    validateStreamOrder(records);
    const identity = lengthPrefixedSha256("microstructure.l2-spool-batch.v1", [["created_at", createdAt], ["records", records], ["checkpoints", checkpoints]]);
    const document: L2SpoolDocument = { schema_version: "l2-durable-spool-batch-v1", batch_id: `l2-batch:${identity}`, created_at: createdAt, row_count: records.length, records, checkpoints };
    const data = Buffer.from(`${canonicalJson(document)}\n`);
    await this.assertCapacity(data.byteLength);
    const target = path.join(this.pendingRoot, `${identity}.json`);
    faultHook?.("before_spool_durable");
    let written;
    try { written = await atomicWriteJson(target, document); }
    catch (error) {
      if (!(error instanceof Error) || !error.message.startsWith("immutable target")) throw error;
      const existing = await readFile(target);
      if (!existing.equals(data)) throw new Error("L2 spool identity collision");
      written = { sha256: sha256(existing), bytes: existing.byteLength };
    }
    faultHook?.("after_spool_durable");
    return { batch_id: document.batch_id, path: target, ...written, rows: records.length, created_at: createdAt, durable_latency_us: Number(process.hrtime.bigint() - started) / 1_000 };
  }

  async listPending(): Promise<L2SpoolBatch[]> {
    await this.initialize();
    const output: L2SpoolBatch[] = [];
    for (const name of (await readdir(this.pendingRoot)).filter((item) => item.endsWith(".json")).sort()) {
      const target = path.join(this.pendingRoot, name);
      const raw = await this.readPending(target);
      if (!raw) continue;
      const document = JSON.parse(raw.toString("utf8")) as L2SpoolDocument;
      if (document.schema_version !== "l2-durable-spool-batch-v1" || document.row_count !== document.records.length) throw new Error(`invalid L2 spool: ${target}`);
      const identity = lengthPrefixedSha256("microstructure.l2-spool-batch.v1", [["created_at", document.created_at], ["records", document.records], ["checkpoints", document.checkpoints]]);
      if (document.batch_id !== `l2-batch:${identity}` || name !== `${identity}.json`) throw new Error(`L2 spool identity hash mismatch: ${target}`);
      validateStreamOrder(document.records);
      output.push({ batch_id: document.batch_id, path: target, sha256: sha256(raw), bytes: raw.byteLength, rows: document.row_count, created_at: document.created_at, durable_latency_us: 0 });
    }
    return output;
  }

  private async readPending(target: string): Promise<Buffer | null> {
    for (let attempt = 0; ; attempt++) {
      try {
        const raw = await readFile(target);
        if (attempt) this.observation.bounded_retry_successes++;
        return raw;
      } catch (error) {
        const code = (error as NodeJS.ErrnoException).code;
        if (code === "ENOENT") {
          this.observation.transient_ENOENT++;
          this.observation.concurrent_ack_disappearance++;
          if (attempt) this.observation.bounded_retry_successes++;
          return null;
        }
        if (process.platform === "win32" && (code === "EPERM" || code === "EBUSY") && attempt < 3) {
          this.observation[`transient_${code}`]++;
          await delay(10);
          continue;
        }
        this.observation.persistent_filesystem_failures++;
        throw error;
      }
    }
  }

  async acknowledge(batch: L2SpoolBatch, output: L2LandingOutput): Promise<void> {
    if (output.batch_id !== batch.batch_id || output.spool_sha256 !== batch.sha256) throw new Error("landing output does not attest spool batch");
    if (!path.isAbsolute(output.commit_marker)) throw new Error("invalid commit marker path");
    const marker = path.resolve(output.commit_marker);
    await verifyFile(marker, output.commit_marker_sha256);
    const markerDocument = await readJson<{ batch_id?: string; spool_sha256?: string; segments?: Array<{ batch_id: string; spool_sha256: string }> }>(marker);
    const attested = markerDocument.batch_id === batch.batch_id && markerDocument.spool_sha256 === batch.sha256
      || markerDocument.segments?.some((segment) => segment.batch_id === batch.batch_id && segment.spool_sha256 === batch.sha256);
    if (!attested) throw new Error("durable commit marker does not attest spool batch");
    await verifyFile(batch.path, batch.sha256, batch.bytes);
    await unlink(batch.path);
  }

  private async assertCapacity(nextBytes: number): Promise<void> {
    await this.initialize();
    const names = (await readdir(this.pendingRoot)).filter((item) => item.endsWith(".json"));
    let bytes = 0;
    for (const name of names) {
      try { bytes += (await stat(path.join(this.pendingRoot, name))).size; }
      catch (error) { if ((error as NodeJS.ErrnoException).code !== "ENOENT") throw error; }
    }
    if (names.length >= this.maxBatches || bytes + nextBytes > this.maxBytes) throw new Error("L2_SPOOL_BACKPRESSURE capacity exceeded");
  }
}

export class L2PersistenceCoordinator {
  readonly writer: PersistentL2Writer;
  readonly compactionRunner: IndependentCompactionRunner;

  constructor(readonly spool: L2SpoolStore, readonly bridge: PythonBridge, readonly datasetRoot: string, readonly drainSegments = 10) {
    if (!Number.isSafeInteger(drainSegments) || drainSegments < 1 || drainSegments > 25) throw new Error("drainSegments must be 1-25");
    this.writer = new PersistentL2Writer(bridge, spool.root, datasetRoot);
    this.compactionRunner = new IndependentCompactionRunner(new PythonBridge(bridge.config, bridge.owner), datasetRoot);
  }

  async persist(batch: L2SpoolBatch, jobId: string, faultHook?: (point: L2FaultPoint) => void): Promise<L2LandingOutput> {
    return (await this.persistMany([batch], jobId, faultHook))[0]!;
  }

  async persistMany(batches: readonly L2SpoolBatch[], jobId: string, faultHook?: (point: L2FaultPoint) => void): Promise<L2LandingOutput[]> {
    if (!batches.length || batches.length > 25) throw new Error("persistMany requires 1-25 batches");
    const outputs = await this.writer.writeSegments(batches.map((batch) => batch.path), jobId);
    for (const [index, batch] of batches.entries()) {
      const output = outputs[index]!;
      if (output.schema_version !== "l2-parquet-landing-output-v1" || output.rows_written !== batch.rows) throw new Error("invalid L2 landing response");
      faultHook?.("after_commit_marker_before_spool_delete");
      await this.spool.acknowledge(batch, output);
    }
    return outputs;
  }

  async recover(jobId: string): Promise<L2LandingOutput[]> {
    const output: L2LandingOutput[] = [];
    const pending = await this.spool.listPending();
    for (let index = 0; index < pending.length; index += this.drainSegments) output.push(...await this.persistMany(pending.slice(index, index + this.drainSegments), jobId));
    return output;
  }

  compact(targetBytes = 128 * 1024 * 1024, targetRows = 700_000, force = false): Promise<L2CompactionResult> {
    return this.compactionRunner.compact(targetBytes, targetRows, force);
  }

  async status(): Promise<{ spool_rows: number; spool_bytes: number; oldest_pending_age_ms: number; writer_state: L2WriterState }> {
    const pending = await this.spool.listPending();
    const created = pending.map((batch) => batch.created_at);
    return {
      spool_rows: pending.reduce((sum, batch) => sum + batch.rows, 0),
      spool_bytes: pending.reduce((sum, batch) => sum + batch.bytes, 0),
      oldest_pending_age_ms: created.length ? Math.max(0, Date.now() - Math.min(...created)) : 0,
      writer_state: this.writer.state
    };
  }

  async shutdown(timeoutMs = 2_000): Promise<void> { await this.compactionRunner.stop(); await this.writer.shutdown(timeoutMs); }
}

function add(hash: ReturnType<typeof createHash>, value: string): void {
  const data = Buffer.from(value, "utf8");
  const size = Buffer.allocUnsafe(8);
  size.writeBigUInt64BE(BigInt(data.byteLength));
  hash.update(size).update(data);
}

function validateFrameBase(frame: Omit<ExactL2FrameRecord, "fact_content_hash" | "source_frame_id">): void {
  validateUnsigned(frame.stream_ordinal, "stream_ordinal");
  validateUnsigned(frame.local_frame_ordinal, "local_frame_ordinal");
  validateMillis(frame.received_time, "received_time");
  validateMillis(frame.available_time, "available_time");
  if (frame.available_time < frame.received_time) throw new Error("available_time must be >= received_time");
  if (frame.bid_prices.length !== frame.bid_sizes.length || frame.ask_prices.length !== frame.ask_sizes.length) throw new Error("L2 price/size vector length mismatch");
  for (const [name, value] of Object.entries(frame).filter(([name]) => [
    "first_update_id", "final_update_id", "previous_final_update_id", "last_update_id", "seq_id", "prev_seq_id", "deprecated_checksum", "update_id", "cross_sequence"
  ].includes(name))) {
    if (value !== null && (typeof value !== "string" || !/^-?\d+$/u.test(value))) throw new Error(`${name} must be a decimal integer string`);
  }
}

function validateUnsigned(value: string, name: string): void {
  if (!/^\d+$/u.test(value) || BigInt(value) > U64_MAX) throw new Error(`${name} must fit UINT64`);
}

function validateMillis(value: number, name: string): void {
  if (!Number.isSafeInteger(value)) throw new Error(`${name} must be a safe millisecond integer`);
}

function validateStreamOrder(records: readonly L2AuthoritativeRecord[]): void {
  const previous = new Map<string, bigint>();
  for (const record of records) {
    validateUnsigned(record.stream_ordinal, "stream_ordinal");
    const key = `${record.venue}|${record.venue_symbol}|${record.cycle_id}`;
    const current = BigInt(record.stream_ordinal);
    const prior = previous.get(key);
    if (prior !== undefined && current <= prior) throw new Error("stream_ordinal must increase across frames and controls");
    previous.set(key, current);
  }
}

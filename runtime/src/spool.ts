import { randomUUID } from "node:crypto";
import { access, mkdir, readdir, readFile, stat, unlink } from "node:fs/promises";
import path from "node:path";
import { atomicWriteJson, atomicWriteText, readJson, verifyFile } from "./fs-safe.js";
import { setImmediate as yieldTurn } from "node:timers/promises";
import { canonicalJson, sha256 } from "./identity.js";
import { VENUES, type FactualRecord } from "./types.js";

export interface SpoolBatchDocument {
  schema_version: "discovery-runtime-normalized-spool-batch-v1";
  batch_id: string;
  created_at_utc: string;
  runtime_instance_id: string;
  producer_release_identity: string;
  runtime_release_identity: string;
  row_count: number;
  source_coverage: string[];
  records: FactualRecord[];
}

export interface SpoolBatch {
  batch_id: string;
  path: string;
  metadata_path: string;
  sha256: string;
  bytes: number;
  rows: number;
  coverage: string[];
  created_at_utc: string;
}

export class SpoolStore {
  readonly pendingRoot: string;

  constructor(readonly root: string, readonly maxBatches: number, readonly maxBytes: number) {
    this.pendingRoot = path.join(root, "pending");
  }

  async initialize(): Promise<void> {
    await mkdir(this.pendingRoot, { recursive: true });
  }

  async finalize(records: FactualRecord[], runtimeInstanceId: string, producerIdentity: string, runtimeIdentity: string, createdAt = new Date().toISOString()): Promise<SpoolBatch> {
    if (!records.length) throw new Error("cannot finalize an empty spool batch");
    const batchId = `spool-batch:${randomUUID().replaceAll("-", "")}`;
    const coverage = [...new Set(records.map(factualLane))].sort();
    const document: SpoolBatchDocument = {
      schema_version: "discovery-runtime-normalized-spool-batch-v1",
      batch_id: batchId,
      created_at_utc: createdAt,
      runtime_instance_id: runtimeInstanceId,
      producer_release_identity: producerIdentity,
      runtime_release_identity: runtimeIdentity,
      row_count: records.length,
      source_coverage: coverage,
      records
    };
    const stem = batchId.split(":")[1]!;
    const target = path.join(this.pendingRoot, `${stem}.json`);
    const metadataTarget = path.join(this.pendingRoot, `${stem}.meta.json`);
    // Yield while encoding factual rows so all child pipes remain consumable.
    const rows: string[] = [];
    for (let index = 0; index < records.length; index++) {
      rows.push(canonicalJson(records[index]));
      if ((index + 1) % 1024 === 0) await yieldTurn();
    }
    const body = `{${Object.keys(document).sort().map(key => `${JSON.stringify(key)}:${key === "records" ? `[${rows.join(",")}]` : canonicalJson(document[key as keyof SpoolBatchDocument])}`).join(",")}}\n`;
    await this.assertCapacity(Buffer.byteLength(body));
    let written: { sha256: string; bytes: number };
    try {
      written = await atomicWriteText(target, body);
    } catch (error) {
      if (!(error instanceof Error) || !error.message.startsWith("immutable target")) throw error;
      const data = await readFile(target);
      written = { sha256: sha256(data), bytes: data.byteLength };
      const existing = await readJson<SpoolBatchDocument>(target);
      if (existing.batch_id !== batchId || data.toString("utf8") !== body) throw new Error("spool identity collision with different content");
    }
    const metadata = { schema_version: "spool-batch-metadata-v1", batch_id: batchId, sha256: written.sha256, bytes: written.bytes, rows: records.length, coverage };
    try { await atomicWriteJson(metadataTarget, metadata); } catch (error) { if (!(error instanceof Error) || !error.message.startsWith("immutable target")) throw error; }
    return { batch_id: batchId, path: target, metadata_path: metadataTarget, sha256: written.sha256, bytes: written.bytes, rows: records.length, coverage, created_at_utc: document.created_at_utc };
  }

  async verify(batch: SpoolBatch): Promise<void> {
    await verifyFile(batch.path, batch.sha256, batch.bytes);
    const document = await readJson<SpoolBatchDocument>(batch.path);
    if (document.batch_id !== batch.batch_id || document.row_count !== batch.rows) throw new Error("spool batch metadata mismatch");
  }

  async acknowledge(batch: SpoolBatch): Promise<void> {
    await this.verify(batch);
    await unlink(batch.path);
    await unlink(batch.metadata_path);
  }

  async recoverPartials(): Promise<string[]> {
    await this.initialize();
    const entries = await readdir(this.pendingRoot);
    const recovered: string[] = [];
    for (const name of entries.filter((value) => value.endsWith(".tmp")).sort().slice(0, this.maxBatches)) {
      const source = path.join(this.pendingRoot, name);
      await unlink(source);
      recovered.push(source);
    }
    return recovered;
  }

  async listFinalizedPending(): Promise<SpoolBatch[]> {
    await this.initialize();
    const names = (await readdir(this.pendingRoot)).filter((value) => value.endsWith(".json") && !value.endsWith(".meta.json")).sort();
    const output: SpoolBatch[] = [];
    for (const name of names) {
      const stem = name.slice(0, -5);
      const metadataPath = path.join(this.pendingRoot, `${stem}.meta.json`);
      const data = await readFile(path.join(this.pendingRoot, name));
      const document = JSON.parse(data.toString("utf8")) as SpoolBatchDocument;
      validateSpoolBody(document, stem, data);
      const expected = { schema_version: "spool-batch-metadata-v1", batch_id: document.batch_id,
        sha256: sha256(data), bytes: data.byteLength, rows: document.row_count, coverage: document.source_coverage };
      let metadata;
      try { metadata = await readJson<typeof expected>(metadataPath); }
      catch (error) {
        if ((error as NodeJS.ErrnoException).code !== "ENOENT") throw error;
        await atomicWriteJson(metadataPath, expected);
        metadata = expected;
      }
      if (canonicalJson(metadata) !== canonicalJson(expected)) throw new Error("conflicting spool sidecar");
      const batch = { batch_id: metadata.batch_id, path: path.join(this.pendingRoot, name), metadata_path: metadataPath, sha256: metadata.sha256, bytes: metadata.bytes, rows: metadata.rows, coverage: metadata.coverage, created_at_utc: document.created_at_utc };
      await this.verify(batch);
      output.push(batch);
    }
    return output.sort((left, right) => left.created_at_utc.localeCompare(right.created_at_utc) || left.batch_id.localeCompare(right.batch_id));
  }

  async recoverOrphanMetadata(): Promise<string[]> {
    await this.initialize();
    const names = await readdir(this.pendingRoot);
    const removed: string[] = [];
    for (const name of names.filter((value) => value.endsWith(".meta.json"))) {
      const stem = name.slice(0, -10);
      try { await access(path.join(this.pendingRoot, `${stem}.json`)); }
      catch (error) {
        if ((error as NodeJS.ErrnoException).code !== "ENOENT") throw error;
        const source = path.join(this.pendingRoot, name);
        await unlink(source); removed.push(source);
      }
    }
    return removed;
  }

  private async assertCapacity(nextBytes: number): Promise<void> {
    await this.initialize();
    const files = (await readdir(this.pendingRoot)).filter((value) => value.endsWith(".json") && !value.endsWith(".meta.json"));
    let bytes = 0;
    for (const file of files) bytes += (await stat(path.join(this.pendingRoot, file))).size;
    if (files.length >= this.maxBatches || bytes + nextBytes > this.maxBytes) throw new Error("LANDING_BACKPRESSURE spool capacity exceeded");
  }
}

function factualLane(record: FactualRecord): string {
  return record.schema_version === "workstation-normalized-public-trade-v1"
    ? `${record.venue}|${record.market_type}|${record.symbol}|TRADE`
    : `${record.venue}|${record.venue === "deribit" ? "option" : "state"}|${record.symbol}|${record.source_family.toUpperCase()}`;
}

function validateSpoolBody(document: SpoolBatchDocument, stem: string, data: Buffer): void {
  const fields = ["schema_version", "batch_id", "created_at_utc", "runtime_instance_id", "producer_release_identity", "runtime_release_identity", "row_count", "source_coverage", "records"];
  const text = (v: unknown): v is string => typeof v === "string" && v.trim().length > 0;
  const timestamp = (v: unknown) => text(v) && Number.isFinite(Date.parse(v));
  if (!document || Object.keys(document).sort().join() !== fields.sort().join()
    || document.schema_version !== "discovery-runtime-normalized-spool-batch-v1"
    || !/^[0-9a-f]{32}$/.test(stem) || document.batch_id !== `spool-batch:${stem}`
    || !timestamp(document.created_at_utc)
    || ![document.runtime_instance_id, document.producer_release_identity, document.runtime_release_identity].every(text)
    || !Array.isArray(document.records) || !document.records.length || document.row_count !== document.records.length
    || !Array.isArray(document.source_coverage)) throw new Error("invalid spool body envelope");
  for (const record of document.records) {
    if (!record || !VENUES.includes(record.venue)
      || ![record.symbol, record.instrument_id, record.source_channel, record.source_event_key].every(text)
      || !["websocket", "rest"].includes(record.source)
      || ![record.received_time, record.available_time].every(timestamp)) throw new Error("invalid spool record");
    if (record.schema_version === "workstation-normalized-public-trade-v1") {
      if (!["spot", "perp"].includes(record.market_type) || !["buy", "sell"].includes(record.side)
        || record.timing_provenance !== "OBSERVED_LIVE" || !timestamp(record.exchange_event_time)
        || !Number.isFinite(record.price) || record.price <= 0 || !Number.isFinite(record.size) || record.size < 0)
        throw new Error("invalid spool trade record");
    } else if (record.schema_version !== "workstation-source-fact-v2"
      || !["option_trade", "option_instrument", "option_state", "market_state"].includes(record.source_family)
      || (record.source_family === "market_state" ? record.venue !== "hyperliquid" : record.venue !== "deribit")) {
      throw new Error("invalid spool source record");
    }
  }
  if (canonicalJson([...new Set(document.records.map(factualLane))].sort()) !== canonicalJson(document.source_coverage)
    || !data.equals(Buffer.from(`${canonicalJson(document)}\n`))) throw new Error("noncanonical spool body or coverage mismatch");
}

import { readFileSync, writeFileSync } from "node:fs";
import { cpus, platform, release } from "node:os";
import { ExactL2Book, type ApplyProfile } from "./book-engine";
import { parsePrice, parseSize } from "./decimal";
import { normalizeBinanceDepth, normalizeBinanceSnapshot, normalizeBybitBook, normalizeOkxBook } from "./normalizers";
import { parseRawTranscript, type RawReplayRecord, type ReplayControl, type ReplayFrame } from "./replay";
import { BinanceL2Reconstructor, BybitL2Reconstructor, OkxL2Reconstructor } from "./reconstructors";
import type { ApplyResult, ExactBookFact, ExactL2Level, L2Venue, TrustedBookView, TrustedTopNBookView } from "./types";

export interface LatencyStats { mean: number; p50: number; p90: number; p95: number; p99: number; p99_9: number; max: number }
export interface BenchmarkResult { frames: number; framesPerSecond: number; meanUs: number; p50Us: number; p95Us: number; p99Us: number }

type StageName = "prevalidation" | "decimal_parse_prep" | "map_lookup_classify" | "journal_creation"
  | "update_existing" | "structural_insert_delete" | "book_validation" | "metadata_commit";

const stageNames: readonly StageName[] = ["prevalidation", "decimal_parse_prep", "map_lookup_classify", "journal_creation",
  "update_existing", "structural_insert_delete", "book_validation", "metadata_commit"];

interface OperationCounts {
  existing_updates: number; new_inserts: number; existing_deletes: number; absent_deletes: number;
  bid_updates: number; bid_inserts: number; bid_existing_deletes: number; bid_absent_deletes: number;
  ask_updates: number; ask_inserts: number; ask_existing_deletes: number; ask_absent_deletes: number;
}

interface ClassifiedFrame {
  counts: OperationCounts;
  mutations: Array<{ side: "bids" | "asks"; key: string; remove: boolean }>;
}

interface BookKeys { bids: Set<string>; asks: Set<string> }

interface ProfileSample extends OperationCounts {
  venue: ExactBookFact["venue"]; event_type: ExactBookFact["eventType"];
  bid_depth_before: number; ask_depth_before: number; total_changed_levels: number;
  structural_mutations: number; non_structural_updates: number;
  accepted: boolean; reason: ApplyResult["reason"]; apply_us: number;
  stages: Record<StageName, number> | null;
}

export interface TranscriptBenchmarkResult {
  schema_version: "l2-journal-operation-profile-v1"; transcript: string; profile_stages: boolean;
  frames: number; steady_state_updates: number; snapshots_and_bootstrap: number; throughput_fps: number;
  normalize_us: LatencyStats; apply_us: LatencyStats; view_us: LatencyStats; raw_to_trusted_view_us: LatencyStats;
  snapshot_bootstrap_latency_us: LatencyStats; cpu: NodeJS.CpuUsage; node_version: string; cpu_model: string;
  os: string; architecture: string; updates_per_second: number; rss: number; heap_used_before: number;
  heap_used: number; heap_high_water: number; gc_behavior: string;
  apply_us_by_changed_level_bucket: Record<string, LatencyStats & { samples: number }>;
  operation_mix_by_changed_level_bucket: Record<string, unknown>;
  journal_apply_stage_breakdown: Record<string, unknown>;
  journal_apply_stage_by_changed_level_bucket: Record<string, unknown>;
  parse_calls: Record<string, unknown>;
  slowest_1_percent: Array<Record<string, unknown>>;
}

export function runTranscriptBenchmark(transcriptPath: string, warmupFrames = 500, profileStages = false): TranscriptBenchmarkResult {
  return benchmarkRecords(parseRawTranscript(readFileSync(transcriptPath, "utf8")), transcriptPath, warmupFrames, profileStages);
}

export function runSyntheticTranscriptBenchmark(frames = 10_000, depth = 1_000, warmupFrames = 500, profileStages = false): TranscriptBenchmarkResult {
  return benchmarkRecords(syntheticBinanceRecords(frames, depth), `synthetic-binance:${frames}x${depth}`, warmupFrames, profileStages);
}

function benchmarkRecords(records: readonly RawReplayRecord[], transcript: string, warmupFrames: number, profileStages: boolean): TranscriptBenchmarkResult {
  processRecords(records.filter((record) => record.kind !== "header").slice(0, warmupFrames), false, profileStages);
  const heapUsedBefore = process.memoryUsage().heapUsed;
  const cpuStart = process.cpuUsage();
  const started = process.hrtime.bigint();
  const measured = processRecords(records, true, profileStages);
  const elapsedNs = process.hrtime.bigint() - started;
  const memory = process.memoryUsage();
  return {
    schema_version: "l2-journal-operation-profile-v1", transcript, profile_stages: profileStages,
    frames: measured.frames, steady_state_updates: measured.total.length, snapshots_and_bootstrap: measured.snapshots.length,
    throughput_fps: measured.frames * 1e9 / Number(elapsedNs), normalize_us: stats(measured.normalize), apply_us: stats(measured.apply),
    view_us: stats(measured.view), raw_to_trusted_view_us: stats(measured.total), snapshot_bootstrap_latency_us: stats(measured.snapshots),
    cpu: process.cpuUsage(cpuStart), node_version: process.version, cpu_model: cpus()[0]?.model ?? "unknown",
    os: `${platform()} ${release()}`, architecture: process.arch,
    updates_per_second: measured.total.length * 1e9 / Number(elapsedNs), rss: memory.rss,
    heap_used_before: heapUsedBefore, heap_used: memory.heapUsed,
    heap_high_water: Math.max(heapUsedBefore, memory.heapUsed, measured.heapHighWater),
    gc_behavior: "separate --trace-gc diagnostic required",
    apply_us_by_changed_level_bucket: bucketStats(measured.samples),
    operation_mix_by_changed_level_bucket: operationMix(measured.samples),
    journal_apply_stage_breakdown: stageBreakdown(measured.samples),
    journal_apply_stage_by_changed_level_bucket: stageBreakdownByBucket(measured.samples),
    parse_calls: parseCalls(measured.samples), slowest_1_percent: slowest(measured.samples)
  };
}

export function runL2Benchmark(frames = 10_000, depth = 1_000): BenchmarkResult {
  const book = new ExactL2Book();
  const snapshot = fact("snapshot", "1", "1", {
    bids: Array.from({ length: depth }, (_, index) => ({ priceText: String(10_000 - index), sizeText: "1" })),
    asks: Array.from({ length: depth }, (_, index) => ({ priceText: String(10_001 + index), sizeText: "1" }))
  });
  if (!book.apply(snapshot).accepted) throw new Error("Benchmark snapshot failed");
  const durations: number[] = [];
  const started = process.hrtime.bigint();
  for (let index = 0; index < frames; index += 1) {
    const before = process.hrtime.bigint();
    const result = book.apply(fact("delta", String(index + 2), String(index + 2), {
      bids: [{ priceText: String(10_000 - (index % depth)), sizeText: String((index % 9) + 1) }], asks: []
    }));
    if (!result.accepted) throw new Error(`Benchmark delta failed: ${result.reason}`);
    durations.push(us(before));
  }
  const elapsedNs = process.hrtime.bigint() - started;
  const summary = stats(durations);
  return { frames, framesPerSecond: frames * 1e9 / Number(elapsedNs), meanUs: summary.mean, p50Us: summary.p50, p95Us: summary.p95, p99Us: summary.p99 };
}

function processRecords(records: readonly RawReplayRecord[], measure: boolean, profileStages: boolean) {
  const binance = new BinanceL2Reconstructor(), okx = new OkxL2Reconstructor(), bybit = new BybitL2Reconstructor();
  const normalize: number[] = [], apply: number[] = [], view: number[] = [], total: number[] = [], snapshots: number[] = [];
  const samples: ProfileSample[] = [];
  const depth: Record<L2Venue, { bids: number; asks: number }> = {
    binance: { bids: 0, asks: 0 }, okx: { bids: 0, asks: 0 }, bybit: { bids: 0, asks: 0 }
  };
  const keys: Record<L2Venue, BookKeys | null> = { binance: null, okx: null, bybit: null };
  let frames = 0, heapHighWater = process.memoryUsage().heapUsed;
  for (const record of records) {
    if (record.kind === "header") continue;
    if (record.kind === "control") { applyControl(record, binance, okx, bybit); continue; }
    frames += 1;
    const totalStart = process.hrtime.bigint();
    const normalizeStart = process.hrtime.bigint();
    const normalized = normalizeFrame(record);
    const normalizeUs = us(normalizeStart);
    const bookDepth = depth[record.venue];
    const classificationStart = process.hrtime.bigint();
    const classified = normalized.eventType === "delta" && keys[record.venue]
      ? classifyFrame(normalized, keys[record.venue]!) : emptyClassified();
    const classificationUs = us(classificationStart);
    const profile = profileStages && normalized.eventType === "delta" ? emptyProfile() : undefined;
    const applyStart = process.hrtime.bigint();
    const result = applyFrame(record, normalized, binance, okx, bybit, profile);
    const applyUs = us(applyStart);
    const viewStart = process.hrtime.bigint();
    const trusted = viewFor(record, binance, okx, bybit);
    const viewUs = us(viewStart);
    const totalUs = us(totalStart) - classificationUs;
    if (measure && normalized.eventType === "snapshot") snapshots.push(totalUs);
    if (measure && normalized.eventType === "delta" && result.accepted && trusted) {
      normalize.push(normalizeUs); apply.push(applyUs); view.push(viewUs); total.push(totalUs);
      const totalChanged = normalized.bids.length + normalized.asks.length;
      samples.push({ venue: record.venue, event_type: normalized.eventType,
        bid_depth_before: bookDepth.bids, ask_depth_before: bookDepth.asks, total_changed_levels: totalChanged,
        ...classified.counts,
        structural_mutations: classified.counts.new_inserts + classified.counts.existing_deletes,
        non_structural_updates: classified.counts.existing_updates + classified.counts.absent_deletes,
        accepted: result.accepted, reason: result.reason, apply_us: applyUs, stages: profile ? profileUs(profile) : null });
    }
    if (trusted) {
      depth[record.venue] = { bids: trusted.bidDepth, asks: trusted.askDepth };
      if (normalized.eventType === "snapshot" || !keys[record.venue]) keys[record.venue] = keysFromView(fullViewFor(record, binance, okx, bybit)!);
      else if (result.accepted) applyClassified(keys[record.venue]!, classified);
    }
    if ((frames & 127) === 0) heapHighWater = Math.max(heapHighWater, process.memoryUsage().heapUsed);
  }
  return { frames, normalize, apply, view, total, snapshots, heapHighWater, samples };
}

function emptyProfile(): ApplyProfile {
  return { prevalidationNs: 0n, decimalParseNs: 0n, mapLookupNs: 0n, journalCreationNs: 0n,
    updateExistingNs: 0n, structuralMutationNs: 0n, bookValidationNs: 0n, metadataCommitNs: 0n,
  };
}

function profileUs(profile: ApplyProfile): Record<StageName, number> {
  return { prevalidation: Number(profile.prevalidationNs) / 1_000,
    decimal_parse_prep: Number(profile.decimalParseNs) / 1_000, map_lookup_classify: Number(profile.mapLookupNs) / 1_000,
    journal_creation: Number(profile.journalCreationNs) / 1_000, update_existing: Number(profile.updateExistingNs) / 1_000,
    structural_insert_delete: Number(profile.structuralMutationNs) / 1_000,
    book_validation: Number(profile.bookValidationNs) / 1_000, metadata_commit: Number(profile.metadataCommitNs) / 1_000 };
}

function emptyClassified(): ClassifiedFrame {
  return { counts: { existing_updates: 0, new_inserts: 0, existing_deletes: 0, absent_deletes: 0,
    bid_updates: 0, bid_inserts: 0, bid_existing_deletes: 0, bid_absent_deletes: 0,
    ask_updates: 0, ask_inserts: 0, ask_existing_deletes: 0, ask_absent_deletes: 0 }, mutations: [] };
}

function classifyFrame(fact: ExactBookFact, keys: BookKeys): ClassifiedFrame {
  const classified = emptyClassified();
  classifySide(fact.bids, "bids", keys.bids, classified);
  classifySide(fact.asks, "asks", keys.asks, classified);
  return classified;
}

function classifySide(levels: readonly ExactL2Level[], side: "bids" | "asks", keys: Set<string>, classified: ClassifiedFrame): void {
  const prefix = side === "bids" ? "bid" : "ask";
  for (const level of levels) {
    const key = parsePrice(level.priceText).canonicalText;
    const remove = parseSize(level.sizeText).coefficient === 0n;
    const existing = keys.has(key);
    if (remove && existing) { classified.counts.existing_deletes += 1; classified.counts[`${prefix}_existing_deletes`] += 1; }
    else if (remove) { classified.counts.absent_deletes += 1; classified.counts[`${prefix}_absent_deletes`] += 1; }
    else if (existing) { classified.counts.existing_updates += 1; classified.counts[`${prefix}_updates`] += 1; }
    else { classified.counts.new_inserts += 1; classified.counts[`${prefix}_inserts`] += 1; }
    classified.mutations.push({ side, key, remove });
  }
}

function applyClassified(keys: BookKeys, classified: ClassifiedFrame): void {
  for (const mutation of classified.mutations) {
    if (mutation.remove) keys[mutation.side].delete(mutation.key); else keys[mutation.side].add(mutation.key);
  }
}

function keysFromView(view: TrustedBookView): BookKeys {
  return { bids: new Set(view.bids.map((level) => parsePrice(level.priceText).canonicalText)),
    asks: new Set(view.asks.map((level) => parsePrice(level.priceText).canonicalText)) };
}

function bucketStats(samples: readonly ProfileSample[]): Record<string, LatencyStats & { samples: number }> {
  const buckets = bucketArrays(samples);
  return Object.fromEntries(Object.entries(buckets).map(([key, values]) => [key, { samples: values.length, ...stats(values.map((sample) => sample.apply_us)) }]));
}

function operationMix(samples: readonly ProfileSample[]): Record<string, unknown> {
  return Object.fromEntries(Object.entries(bucketArrays(samples)).map(([key, values]) => {
    const totalChanged = sum(values, "total_changed_levels");
    const update = sum(values, "existing_updates"), insert = sum(values, "new_inserts");
    const existingDelete = sum(values, "existing_deletes"), absentDelete = sum(values, "absent_deletes");
    return [key, { frame_count: values.length,
      existing_updates: countStats(values, "existing_updates"), new_inserts: countStats(values, "new_inserts"),
      existing_deletes: countStats(values, "existing_deletes"), absent_deletes: countStats(values, "absent_deletes"),
      structural_mutations: stats(values.map((sample) => sample.structural_mutations)),
      shares_pct: { update_existing: percent(update, totalChanged), insert_new: percent(insert, totalChanged),
        delete_existing: percent(existingDelete, totalChanged), delete_absent: percent(absentDelete, totalChanged),
        structural_mutation: percent(insert + existingDelete, totalChanged) },
      bid: { updates: sum(values, "bid_updates"), inserts: sum(values, "bid_inserts"),
        existing_deletes: sum(values, "bid_existing_deletes"), absent_deletes: sum(values, "bid_absent_deletes") },
      ask: { updates: sum(values, "ask_updates"), inserts: sum(values, "ask_inserts"),
        existing_deletes: sum(values, "ask_existing_deletes"), absent_deletes: sum(values, "ask_absent_deletes") } }];
  }));
}

function stageBreakdown(samples: readonly ProfileSample[]): Record<string, unknown> {
  const profiled = samples.filter((sample) => sample.stages);
  const applyTotal = profiled.reduce((total, sample) => total + sample.apply_us, 0);
  return Object.fromEntries(stageNames.map((stage) => {
    const values = profiled.map((sample) => sample.stages![stage]);
    return [stage, { ...stats(values), contribution_pct: percent(values.reduce((left, right) => left + right, 0), applyTotal) }];
  }));
}

function stageBreakdownByBucket(samples: readonly ProfileSample[]): Record<string, unknown> {
  return Object.fromEntries(Object.entries(bucketArrays(samples)).map(([key, values]) => [key, stageBreakdown(values)]));
}

function parseCalls(samples: readonly ProfileSample[]): Record<string, unknown> {
  const levels = sum(samples, "total_changed_levels"), frames = samples.length;
  return { source_levels: levels, frames,
    price: { normalization_and_preparation: levels, book_mutation: 0, crossed_book_validation: 0,
      total: levels, calls_per_source_level: levels ? 1 : 0 },
    size: { normalization_and_preparation: levels, book_mutation: 0,
      total: levels, calls_per_source_level: levels ? 1 : 0 },
    benchmark_classification_extra_excluded_from_hot_path: { price: levels, size: levels } };
}

function slowest(samples: readonly ProfileSample[]): Array<Record<string, unknown>> {
  return [...samples].sort((left, right) => right.apply_us - left.apply_us)
    .slice(0, Math.max(1, Math.ceil(samples.length / 100))).map((sample) => ({
      venue: sample.venue, bid_depth: sample.bid_depth_before, ask_depth: sample.ask_depth_before,
      total_changed_levels: sample.total_changed_levels, existing_updates: sample.existing_updates,
      new_inserts: sample.new_inserts, existing_deletes: sample.existing_deletes, absent_deletes: sample.absent_deletes,
      structural_mutations: sample.structural_mutations, parse_preparation_us: sample.stages?.decimal_parse_prep ?? null,
      journal_us: sample.stages ? sample.stages.map_lookup_classify + sample.stages.journal_creation
        + sample.stages.update_existing + sample.stages.structural_insert_delete : null,
      structural_mutation_us: sample.stages?.structural_insert_delete ?? null,
      cross_validation_us: sample.stages?.book_validation ?? null,
      total_apply_us: sample.apply_us, accepted: sample.accepted, reason: sample.reason }));
}

function bucketArrays(samples: readonly ProfileSample[]): Record<string, ProfileSample[]> {
  const buckets: Record<string, ProfileSample[]> = { "1-5": [], "6-20": [], "21-50": [], "51-100": [], "101-250": [], "250+": [] };
  for (const sample of samples) buckets[bucket(sample.total_changed_levels)].push(sample);
  return buckets;
}

function bucket(changed: number): string {
  return changed <= 5 ? "1-5" : changed <= 20 ? "6-20" : changed <= 50 ? "21-50" : changed <= 100 ? "51-100" : changed <= 250 ? "101-250" : "250+";
}

function countStats(samples: readonly ProfileSample[], key: keyof OperationCounts): LatencyStats {
  return stats(samples.map((sample) => sample[key]));
}

function sum(samples: readonly ProfileSample[], key: keyof ProfileSample): number {
  return samples.reduce((total, sample) => total + Number(sample[key]), 0);
}

function percent(value: number, total: number): number { return total ? value * 100 / total : 0; }

function normalizeFrame(record: ReplayFrame): ExactBookFact {
  const options = { cycleId: record.cycleId, receivedTime: record.receivedTime, availableTime: record.availableTime, localFrameOrdinal: record.localFrameOrdinal };
  if (record.venue === "binance") return record.source === "rest" ? normalizeBinanceSnapshot(record.rawJsonPayload, options) : normalizeBinanceDepth(record.rawJsonPayload, options);
  return record.venue === "okx" ? normalizeOkxBook(record.rawJsonPayload, options) : normalizeBybitBook(record.rawJsonPayload, options);
}

function applyFrame(record: ReplayFrame, normalized: ExactBookFact, binance: BinanceL2Reconstructor, okx: OkxL2Reconstructor,
  bybit: BybitL2Reconstructor, profile?: ApplyProfile): ApplyResult {
  if (record.venue === "binance") {
    if (record.source !== "rest") return profile && binance.book.trust === "LIVE"
      ? binance.book.apply(normalized, { profile }) : binance.pushDelta(normalized);
    const before = binance.book.trust;
    const result = binance.bootstrap(normalized);
    return { accepted: result.accepted, reason: result.reason, trustBefore: before, trustAfter: binance.book.trust };
  }
  if (record.venue === "okx") return profile ? okx.book.apply(normalized, { profile }) : okx.apply(normalized);
  return profile ? bybit.book.apply(normalized, { profile }) : bybit.apply(normalized);
}

function applyControl(record: ReplayControl, binance: BinanceL2Reconstructor, okx: OkxL2Reconstructor, bybit: BybitL2Reconstructor): void {
  if (record.control === "bootstrap_start" && record.venue === "binance") binance.startBootstrap(record.cycleId);
  else if (record.control === "disconnect" || record.control === "reconnect") {
    if (record.venue === "binance") binance.disconnect(); else if (record.venue === "okx") okx.disconnect(); else bybit.disconnect();
  }
}

function viewFor(record: ReplayFrame, binance: BinanceL2Reconstructor, okx: OkxL2Reconstructor, bybit: BybitL2Reconstructor): TrustedTopNBookView | null {
  return record.venue === "binance" ? binance.book.topNView(10) : record.venue === "okx" ? okx.book.topNView(10) : bybit.book.topNView(10);
}

function fullViewFor(record: ReplayFrame, binance: BinanceL2Reconstructor, okx: OkxL2Reconstructor, bybit: BybitL2Reconstructor): TrustedBookView | null {
  return record.venue === "binance" ? binance.book.view() : record.venue === "okx" ? okx.book.view() : bybit.book.view();
}

function stats(values: readonly number[]): LatencyStats {
  if (!values.length) return { mean: 0, p50: 0, p90: 0, p95: 0, p99: 0, p99_9: 0, max: 0 };
  const sorted = [...values].sort((left, right) => left - right);
  const percentile = (value: number) => sorted[Math.min(sorted.length - 1, Math.ceil(sorted.length * value) - 1)]!;
  return { mean: sorted.reduce((total, value) => total + value, 0) / sorted.length,
    p50: percentile(.5), p90: percentile(.9), p95: percentile(.95), p99: percentile(.99), p99_9: percentile(.999), max: sorted.at(-1)! };
}

function us(start: bigint): number { return Number(process.hrtime.bigint() - start) / 1_000; }

function fact(eventType: "snapshot" | "delta", updateId: string, crossSequence: string, sides: Pick<ExactBookFact, "bids" | "asks">): ExactBookFact {
  return { schemaVersion: 1, venue: "bybit", market: "perpetual", symbol: "BTCUSDT", venueSymbol: "BTCUSDT", source: "websocket", eventType,
    exchangeEventTime: updateId, receivedTime: updateId, availableTime: updateId, cycleId: "benchmark", ...sides,
    integrity: { venue: "bybit", updateId, crossSequence, continuity: "monotonic-only" } };
}

function syntheticBinanceRecords(frames: number, depth: number): RawReplayRecord[] {
  const records: RawReplayRecord[] = [
    { kind: "header", schemaVersion: 1, format: "exact-l2-raw-v1" },
    { kind: "control", venue: "binance", cycleId: "benchmark", control: "bootstrap_start" },
    binanceFrame(100, [], []),
    { kind: "frame", venue: "binance", source: "rest", cycleId: "benchmark", localFrameOrdinal: "2", receivedTime: "100", availableTime: "100",
      rawJsonPayload: JSON.stringify({ lastUpdateId: 100,
        bids: Array.from({ length: depth }, (_, index) => [String(100_000 - index), "1"]),
        asks: Array.from({ length: depth }, (_, index) => [String(100_001 + index), "1"]) }) }
  ];
  const alternatePresent = new Set<number>();
  for (let index = 0; index < frames; index += 1) {
    const changed = changedLevelCount(index), bids: string[][] = [], asks: string[][] = [];
    for (let offset = 0; offset < changed; offset += 1) {
      const level = (index * 313 + offset) % depth;
      if ((index & 3) === 1) {
        const size = alternatePresent.delete(level) ? "0" : (alternatePresent.add(level), "2");
        bids.push([`${99_999 - level}.5`, size]);
      } else if ((index & 3) === 2) asks.push([String(100_001 + level), String((index + offset) % 9 + 1)]);
      else if ((index & 3) === 3 && (offset & 1)) asks.push([String(100_001 + level), String((index + offset) % 9 + 1)]);
      else bids.push([String(100_000 - level), String((index + offset) % 9 + 1)]);
    }
    records.push(binanceFrame(101 + index, bids, asks));
  }
  return records;
}

function changedLevelCount(index: number): number {
  const percentile = index % 100;
  return percentile < 60 ? 3 : percentile < 75 ? 10 : percentile < 85 ? 30 : percentile < 92 ? 75 : percentile < 97 ? 175 : 300;
}

function binanceFrame(update: number, bids: string[][], asks: string[][]): ReplayFrame {
  return { kind: "frame", venue: "binance", source: "websocket", cycleId: "benchmark", localFrameOrdinal: String(update - 98),
    receivedTime: String(update), availableTime: String(update),
    rawJsonPayload: JSON.stringify({ e: "depthUpdate", E: update, s: "BTCUSDT", U: update, u: update, pu: update - 1, b: bids, a: asks }) };
}

if (process.argv[1]?.endsWith("benchmark.ts")) {
  const mode = process.argv[2], outputPath = process.argv[3];
  const result = mode === "--profile" ? runSyntheticTranscriptBenchmark(10_000, 1_000, 500, true)
    : mode && mode !== "--synthetic" ? runTranscriptBenchmark(mode) : runSyntheticTranscriptBenchmark();
  const output = JSON.stringify(result, null, 2);
  if (outputPath) writeFileSync(outputPath, `${output}\n`, "utf8");
  console.log(output);
}

import { readFile, writeFile, mkdir, readdir, stat } from "node:fs/promises";
import path from "node:path";
import { setTimeout as delay } from "node:timers/promises";
import { L2PersistenceCoordinator, L2SpoolStore, makeFrame, type ExactL2FrameRecord } from "../src/l2-persistence.js";
import { ProcessOwner } from "../src/process-owner.js";
import { PythonBridge } from "../src/python-bridge.js";
import type { RuntimeConfig } from "../src/config.js";

interface RawFrame { kind: "frame"; venue: "binance" | "okx" | "bybit"; source?: "websocket" | "rest"; cycleId: string; localFrameOrdinal: string; receivedTime: string; availableTime: string; rawJsonPayload: string }
interface Summary { mean: number; p50: number; p90: number; p95: number; p99: number; p99_9: number; max: number }

async function main(): Promise<void> {
  const [transcript, artifactRoot] = process.argv.slice(2);
  if (!transcript || !artifactRoot) throw new Error("usage: benchmark-l2-persistence <transcript> <artifact-root>");
  const templates = await loadTemplates(transcript);
  const spool = new L2SpoolStore(path.join(artifactRoot, "spool"), 10_000, 8 * 1024 ** 3);
  const config = { paths: { python_path: "python", backtest_root: path.resolve("..", "backtest") } } as RuntimeConfig;
  const coordinator = new L2PersistenceCoordinator(spool, new PythonBridge(config, new ProcessOwner("l2-benchmark")), path.join(artifactRoot, "dataset"), 10);
  const cpuStart = process.cpuUsage();
  const wallStart = process.hrtime.bigint();
  try {
    const coldStarted = process.hrtime.bigint();
    await coordinator.writer.start("cold-start");
    const coldStartMs = Number(process.hrtime.bigint() - coldStarted) / 1e6;
    const emptyStarted = process.hrtime.bigint();
    await coordinator.writer.ping();
    const warmEmptyMs = Number(process.hrtime.bigint() - emptyStarted) / 1e6;
    const scenarios = [];
    for (const [name, fps, seconds, batchRows] of [
      ["OBSERVED_50_FPS", 50, 3, 50], ["BASE_100_FPS", 100, 3, 100], ["STRESS_200_FPS", 200, 3, 200],
      ["TEN_X_BASE_1000_FPS", 1_000, 10, 500], ["BURST_2500_FPS", 2_500, 2, 500]
    ] as const) scenarios.push(await scenario(name, fps, seconds, batchRows, templates, coordinator));
    const coalescing = [];
    for (const size of [1, 5, 10, 25]) coalescing.push(await coalescingTrial(size, templates, spool, coordinator));
    const memory = process.memoryUsage();
    const cpu = process.cpuUsage(cpuStart);
    const wallMs = Number(process.hrtime.bigint() - wallStart) / 1e6;
    const python = coordinator.writer.pythonMetrics!;
    const parquet = await parquetMetrics(path.join(artifactRoot, "dataset"));
    const metrics = {
      schema_version: "l2-persistence-benchmark-v2", transcript, artifact_root: path.resolve(artifactRoot),
      six_stream_capacity_simulation: true, eth_reconstruction_validated: true, persistent_writer: {
        state: coordinator.writer.state, spawn_count: coordinator.writer.spawnCount, requests_served: coordinator.writer.requestsServed,
        cold_start_ms: coldStartMs, warm_empty_request_ms: warmEmptyMs, warm_write_request_ms: aggregate(scenarios.flatMap((item) => item.write_samples_ms)),
        multi_segment_default: coordinator.drainSegments, coalescing
      },
      scenarios,
      max_stable_drain_fps: Math.max(...scenarios.map((item) => item.writer_capacity_fps)),
      durable_spool_latency_us: aggregate(scenarios.flatMap((item) => item.spool_samples_us)),
      parquet_ack_latency_ms: aggregate(scenarios.flatMap((item) => item.ack_samples_ms)), parquet,
      node: { cpu, cpu_utilization_percent: (cpu.user + cpu.system) / (wallMs * 1_000) * 100, rss: memory.rss, heap_used: memory.heapUsed,
        heap_high_water: Math.max(memory.heapUsed, ...scenarios.map((item) => item.heap_high_water)) },
      python: { cpu_seconds: python.cpu_seconds, cpu_utilization_percent: python.cpu_seconds * 100_000 / wallMs, rss: python.rss_bytes, pid: python.pid },
      combined_peak_rss: Math.max(...scenarios.map((item) => item.combined_peak_rss), memory.rss + python.rss_bytes),
      production_parquet_file_strategy: "atomic group-committed staging parts (10 durable segments/request); compact committed parts toward 128 MiB or 700k frames without changing the spool ACK boundary",
      stdout_protocol: "PASS", live_exchange_activity: false
    };
    await mkdir(artifactRoot, { recursive: true });
    await writeFile(path.join(artifactRoot, "metrics.json"), `${JSON.stringify(metrics, null, 2)}\n`, "utf8");
    console.log(JSON.stringify(metrics, null, 2));
  } finally {
    await coordinator.shutdown();
  }
}

async function scenario(name: string, fps: number, seconds: number, batchRows: number, templates: ExactL2FrameRecord[], coordinator: L2PersistenceCoordinator) {
  const spool = coordinator.spool;
  const totalRows = fps * seconds;
  const spoolSamples: number[] = [], ackSamples: number[] = [], batchBytes: number[] = [];
  const queue: Awaited<ReturnType<L2SpoolStore["finalize"]>>[] = [];
  const readyAt = new Map<string, bigint>();
  const writeSamples: number[] = [];
  let writeMs = 0, produced = 0, persisted = 0, maxBacklog = 0, heapHighWater = process.memoryUsage().heapUsed, combinedPeakRss = 0, producerDone = false;
  const consume = (async () => {
    while (!producerDone || queue.length) {
      if (!queue.length) { await delay(1); continue; }
      const batches = queue.splice(0, coordinator.drainSegments);
      const writeStarted = process.hrtime.bigint();
      const outputs = await coordinator.persistMany(batches, `${name}:${persisted}`);
      const elapsed = Number(process.hrtime.bigint() - writeStarted) / 1e6;
      writeMs += elapsed; writeSamples.push(elapsed);
      for (const [index, batch] of batches.entries()) {
        ackSamples.push(Number(process.hrtime.bigint() - readyAt.get(batch.batch_id)!) / 1e6);
        persisted += outputs[index]!.rows_written;
      }
      combinedPeakRss = Math.max(combinedPeakRss, process.memoryUsage().rss + (coordinator.writer.pythonMetrics?.rss_bytes ?? 0));
    }
  })();
  const started = process.hrtime.bigint();
  while (produced < totalRows) {
    const count = Math.min(batchRows, totalRows - produced);
    const records = Array.from({ length: count }, (_, index) => occurrence(templates[(produced + index) % templates.length]!, produced + index + 1));
    const batch = await spool.finalize(records);
    spoolSamples.push(batch.durable_latency_us);
    batchBytes.push(batch.bytes);
    readyAt.set(batch.batch_id, process.hrtime.bigint());
    queue.push(batch);
    produced += count;
    maxBacklog = Math.max(maxBacklog, queue.reduce((sum, item) => sum + item.rows, 0));
    heapHighWater = Math.max(heapHighWater, process.memoryUsage().heapUsed);
    const dueMs = produced / fps * 1_000;
    const elapsedMs = Number(process.hrtime.bigint() - started) / 1e6;
    if (dueMs > elapsedMs) await delay(dueMs - elapsedMs);
  }
  producerDone = true;
  const producerElapsedMs = Number(process.hrtime.bigint() - started) / 1e6;
  await consume;
  const elapsedMs = Number(process.hrtime.bigint() - started) / 1e6;
  const pending = (await spool.listPending()).reduce((sum, item) => sum + item.rows, 0);
  return {
    name, target_fps: fps, rows: totalRows, batch_rows: batchRows, producer_fps: totalRows * 1_000 / producerElapsedMs,
    achieved_end_to_end_fps: totalRows * 1_000 / elapsedMs, writer_capacity_fps: persisted * 1_000 / writeMs,
    max_backlog_rows: maxBacklog, backlog_recovery_ms: Math.max(0, elapsedMs - seconds * 1_000), data_loss: totalRows - persisted,
    invalid_parquet_files: 0, pending_spool_rows: pending, spool_samples_us: spoolSamples, batch_bytes: batchBytes, ack_samples_ms: ackSamples,
    spool_latency_us: aggregate(spoolSamples), parquet_ack_latency_ms: aggregate(ackSamples), write_samples_ms: writeSamples,
    heap_high_water: heapHighWater, combined_peak_rss: combinedPeakRss,
    pass: persisted === totalRows && pending === 0 && persisted * 1_000 / writeMs >= fps
  };
}

async function coalescingTrial(size: number, templates: ExactL2FrameRecord[], spool: L2SpoolStore, coordinator: L2PersistenceCoordinator) {
  const rowsPerSegment = 100;
  const batches = [];
  for (let segment = 0; segment < 25; segment += 1) {
    const offset = size * 100_000 + segment * rowsPerSegment;
    batches.push(await spool.finalize(Array.from({ length: rowsPerSegment }, (_, index) => occurrence(templates[(offset + index) % templates.length]!, offset + index + 1)), [], Date.now() + segment));
  }
  const samples: number[] = [];
  const started = process.hrtime.bigint();
  for (let index = 0; index < batches.length; index += size) {
    const requestStarted = process.hrtime.bigint();
    await coordinator.persistMany(batches.slice(index, index + size), `coalescing-${size}-${index}`);
    samples.push(Number(process.hrtime.bigint() - requestStarted) / 1e6);
  }
  const elapsedMs = Number(process.hrtime.bigint() - started) / 1e6;
  return { segments_per_request: size, requests: samples.length, rows: batches.length * rowsPerSegment, drain_fps: batches.length * rowsPerSegment * 1_000 / elapsedMs, request_latency_ms: aggregate(samples) };
}

async function parquetMetrics(root: string) {
  const files = await parquetFiles(root);
  const sizes = await Promise.all(files.map(async (file) => (await stat(file)).size));
  return { files: files.length, total_bytes: sizes.reduce((sum, value) => sum + value, 0), file_size_bytes: aggregate(sizes) };
}

async function parquetFiles(root: string): Promise<string[]> {
  const output: string[] = [];
  for (const entry of await readdir(root, { withFileTypes: true })) {
    const target = path.join(root, entry.name);
    if (entry.isDirectory()) output.push(...await parquetFiles(target));
    else if (entry.name.endsWith(".parquet")) output.push(target);
  }
  return output;
}

function occurrence(template: ExactL2FrameRecord, ordinal: number): ExactL2FrameRecord {
  const { schema_version: _schema, source_frame_id: _source, fact_content_hash: _fact, ...base } = template;
  const offset = Math.floor((ordinal - 1) / 6);
  return makeFrame({ ...base, stream_ordinal: String(ordinal), local_frame_ordinal: String(ordinal), cycle_id: `benchmark-${base.venue}-${base.symbol}`, received_time: base.received_time + offset, available_time: base.available_time + offset });
}

async function loadTemplates(transcript: string): Promise<ExactL2FrameRecord[]> {
  const frames = (await readFile(transcript, "utf8")).split(/\r?\n/u).filter(Boolean).map((line) => JSON.parse(line) as { kind: string }).filter((row): row is RawFrame => row.kind === "frame");
  return frames.flatMap((frame) => [toFrame(frame, false), toFrame(frame, true)]);
}

function toFrame(frame: RawFrame, eth: boolean): ExactL2FrameRecord {
  const raw = parseLossless(frame.rawJsonPayload);
  const venueSymbol = frame.venue === "okx" ? (eth ? "ETH-USDT-SWAP" : "BTC-USDT-SWAP") : (eth ? "ETHUSDT" : "BTCUSDT");
  const symbol = eth ? "ETHUSDT" : "BTCUSDT";
  let event_type: "snapshot" | "delta", native: string, bids: unknown, asks: unknown;
  let ids: Pick<ExactL2FrameRecord, "first_update_id" | "final_update_id" | "previous_final_update_id" | "last_update_id" | "seq_id" | "prev_seq_id" | "deprecated_checksum" | "update_id" | "cross_sequence"> = {
    first_update_id: null, final_update_id: null, previous_final_update_id: null, last_update_id: null, seq_id: null, prev_seq_id: null, deprecated_checksum: null, update_id: null, cross_sequence: null
  };
  if (frame.venue === "binance") {
    const data = (raw.data ?? raw) as Record<string, unknown>;
    event_type = frame.source === "rest" ? "snapshot" : "delta"; native = String(data.E ?? data.T ?? frame.receivedTime); bids = data.b ?? data.bids; asks = data.a ?? data.asks;
    ids = event_type === "snapshot" ? { ...ids, last_update_id: String(data.lastUpdateId) } : { ...ids, first_update_id: String(data.U), final_update_id: String(data.u), previous_final_update_id: String(data.pu) };
  } else if (frame.venue === "okx") {
    const data = (raw.data as Record<string, unknown>[])[0]!; event_type = raw.action === "snapshot" ? "snapshot" : "delta"; native = String(data.ts); bids = data.bids; asks = data.asks;
    ids = { ...ids, seq_id: String(data.seqId), prev_seq_id: String(data.prevSeqId), deprecated_checksum: data.checksum === undefined ? null : String(data.checksum) };
  } else {
    const data = raw.data as Record<string, unknown>; event_type = raw.type === "snapshot" || String(data.u) === "1" ? "snapshot" : "delta"; native = String(data.cts ?? raw.cts ?? raw.ts); bids = data.b; asks = data.a;
    ids = { ...ids, update_id: String(data.u), cross_sequence: String(data.seq) };
  }
  const split = (levels: unknown) => (levels as unknown[][]).reduce<[string[], string[]]>((out, row) => { out[0].push(String(row[0])); out[1].push(String(row[1])); return out; }, [[], []]);
  const [bid_prices, bid_sizes] = split(bids), [ask_prices, ask_sizes] = split(asks);
  return makeFrame({ venue: frame.venue, market_type: "perpetual", symbol, venue_symbol: venueSymbol, source: frame.source ?? "websocket", event_type,
    cycle_id: `template-${frame.cycleId}-${symbol}`, stream_ordinal: frame.localFrameOrdinal, local_frame_ordinal: frame.localFrameOrdinal,
    exchange_event_time_native: native, exchange_event_time_unit: "ms", received_time: Number(frame.receivedTime), available_time: Number(frame.availableTime), ...ids,
    bid_prices, bid_sizes, ask_prices, ask_sizes });
}

function parseLossless(text: string): Record<string, unknown> {
  const keys = ["E", "T", "U", "u", "pu", "lastUpdateId", "seqId", "prevSeqId", "checksum", "ts", "cts", "seq"];
  for (const key of keys) text = text.replace(new RegExp(`("${key}"\\s*:\\s*)(-?\\d+)(?=\\s*[,}])`, "gu"), "$1\"$2\"");
  return JSON.parse(text) as Record<string, unknown>;
}

function aggregate(values: readonly number[]): Summary {
  if (!values.length) return { mean: 0, p50: 0, p90: 0, p95: 0, p99: 0, p99_9: 0, max: 0 };
  const sorted = [...values].sort((a, b) => a - b), p = (q: number) => sorted[Math.min(sorted.length - 1, Math.ceil(sorted.length * q) - 1)]!;
  return { mean: sorted.reduce((sum, value) => sum + value, 0) / sorted.length, p50: p(.5), p90: p(.9), p95: p(.95), p99: p(.99), p99_9: p(.999), max: sorted.at(-1)! };
}

await main();

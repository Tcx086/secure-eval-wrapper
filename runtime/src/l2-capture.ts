import { continuousDeadline } from "./continuous-deadline.js";
import { LaneHealth } from "./lane-health.js";
import { workstationWorkerArgs } from "./production-paths.js";
import { once } from "node:events";
import { setTimeout as delay } from "node:timers/promises";
import type { ChildProcess } from "node:child_process";
import { appendFile, mkdir, statfs } from "node:fs/promises";
import path from "node:path";
import { admitL2Paths, l2Layout } from "./path-admission.js";
import { createInterface } from "node:readline";
import { monitorEventLoopDelay, PerformanceObserver, performance } from "node:perf_hooks";
import { atomicReplaceJson, readJson } from "./fs-safe.js";
import type { L2CaptureConfig } from "./l2-config.js";
import { L2ForensicRing } from "./l2-forensic-ring.js";
import { IndependentCompactionRunner, type L2CompactionResult } from "./l2-compaction-runner.js";
import { PersistentL2Writer, type PythonWriterMetrics } from "./l2-persistent-writer.js";
import {
  L2SpoolStore, makeCheckpoint, makeControl, makeFrame,
  type ExactL2FrameRecord, type L2AuthoritativeRecord, type L2CheckpointRecord, type L2ControlEventType, type L2SpoolBatch, type L2Venue
} from "./l2-persistence.js";
import { ProcessOwner } from "./process-owner.js";
import { PythonBridge } from "./python-bridge.js";
import { NormalizationEvidence } from "./normalization-evidence.js";
import { sequenceIntegrityBlockers } from "./readiness.js";
import { DiagnosticJournal, networkObservation } from "./diagnostics.js";

export const L2_CAPTURE_MAX_DURATION_MS = 86_400_000;

type L2Symbol = "BTCUSDT" | "ETHUSDT";
type WorkerEvent = { type: string; [key: string]: unknown };
export interface WorkerFact {
  venue: L2Venue; symbol: L2Symbol; venueSymbol: string; market: "perpetual"; source: "websocket" | "rest";
  eventType: "snapshot" | "delta"; cycleId: string; localFrameOrdinal?: string; exchangeEventTime: string;
  receivedTime: string; availableTime: string; bids: Array<{ priceText: string; sizeText: string }>;
  asks: Array<{ priceText: string; sizeText: string }>; integrity: Record<string, string>;
}

interface Lane {
  venue: L2Venue;
  symbol: L2Symbol;
  venueSymbol: string;
  ordinal: bigint;
  records: L2AuthoritativeRecord[];
  checkpoints: L2CheckpointRecord[];
  spool: L2SpoolStore;
  forensic: L2ForensicRing;
  lastFrame: ExactL2FrameRecord | null;
  hadLive: boolean;
  resyncing: boolean;
  connectionEstablished: boolean;
  subscriptionAcknowledged: boolean;
  liveEntries: number;
  finalTrustState: string;
  trustedRatio: number;
  sourceCoverage?: Record<string, unknown>;
  spoolFailed?: boolean;
  counters: { received_frames: number; normalized_facts: number; persisted_facts: number; sequence_mismatches: number; checkpoints: number; forensic_incidents: number };
  latency: { exact_available_ms: BoundedMetric; trusted_view_ms: BoundedMetric; exact_to_spool_ms: BoundedMetric; parquet_ack_ms: BoundedMetric };
  tail: TailEvent[];
}

export interface L2CaptureReport {
  schema_version: "l2-capture-report-v1";
  run_id: string;
  result: "PASS" | "FAILED";
  capture_result: "PASS" | "FAIL";
  maintenance_result: "PASS" | "DEGRADED" | "FAIL" | "NOT_RUN_UNSAFE";
  readiness_result: "PENDING_VALIDATION" | "FAIL";
  duration_ms: number;
  workers: Array<{ venue: L2Venue; exit_code: number | null; stderr: string; [key: string]: unknown }>;
  lanes: Array<Record<string, unknown>>;
  writer: { state: string; starts: number; restarts: number; requests: number; rss_bytes: number | null; metrics: PythonWriterMetrics | null };
  compaction: L2CompactionResult | null;
  error: string | null;
}

export interface L2CaptureHooks {
  barrier_schema?: string;
  on_fatal?: (error: Error) => void;
  before_finalize?: () => Promise<void>;
  on_landed: (records: L2AuthoritativeRecord[], output: Record<string, unknown>) => Promise<void>;
  on_barrier: (receipt: Record<string, unknown>) => Promise<void>;
}

export class L2CaptureRun {
  private readonly owner: ProcessOwner;
  private readonly runRoot: string;
  private readonly datasetRoot: string;
  private readonly spoolRoot: string;
  private readonly lanes = new Map<string, Lane>();
  private readonly workers: L2CaptureReport["workers"] = [];
  private readonly workerPids = new Set<number>();
  private readonly workerChildren = new Map<number, ChildProcess>();
  private shutdownRequested = false;
  private incidentWrite: Promise<void> = Promise.resolve();
  private lastAck: Record<string, unknown> | null = null;
  private readonly lastLaneAck = new Map<string, {at: number; record: number | null}>();
  private lastCommitMarker: string | null = null;
  private readonly laneHealth = new Map<string, LaneHealth>();
  private readonly interruptedVenues = new Set<L2Venue>();
  private readonly workerAttempts = new Map<L2Venue, number>();
  private readonly workerCoverage: Record<string, Array<Record<string, unknown>>> = {};
  private readonly workerCompletions = new Map<L2Venue, WorkerEvent>();
  private readonly writer: PersistentL2Writer;
  private readonly compactionRunner: IndependentCompactionRunner;
  private compactionTask: Promise<void> | undefined;
  private maintenanceStopping = false;
  private finalizing = false;
  private maintenanceIdleAt = 0;
  private lastObservationWasBoundary = false;
  private compactionDue = false;
  private compactionContinuations = 0;
  private lastCompactionHour = Math.floor(Date.now() / 3_600_000);
  private unsafeDurability = false;
  private captureFailedAt: string | null = null;
  private normalizationRejections = 0;
  private readonly normalizationEvidence = new NormalizationEvidence();
  private readonly transport = new Map<string, { transport_interruptions: number; reconnect_attempts: number; successful_reconnects: number; failed_recovery_episodes: number }>();
  private activeIndex: Record<string, any> = { authority: "DERIVED / REBUILDABLE", lifecycle: "NOT_OBSERVED", health: "UNKNOWN",
    observed_at: null, index_mode: null, active_part_count: null, indexed_landing_marker_count: null,
    indexed_compaction_marker_count: null, index_file_bytes: null, last_incremental_update: null,
    last_successful_reconcile_at: null, last_runtime_ms: null, skipped_busy: 0, last_error: null };
  private eventQueue: Promise<void> = Promise.resolve();
  private landingQueue: Promise<void> = Promise.resolve();
  private compaction: L2CompactionResult | null = null;
  private maintenanceResult: "PASS" | "DEGRADED" | "FAIL" | "NOT_RUN_UNSAFE" = "DEGRADED";
  private maintenanceError: string | null = null;
  private failure: Error | null = null;
  private startedAt = 0;
  private readonly pending = new Map<string, L2SpoolBatch & { lane: string }>();
  private certificationMaintenance = false;
  private maintenanceBarriers: Promise<void> = Promise.resolve();
  private statusIterations = 0;
  private statusQueue: Promise<void> = Promise.resolve();
  private statusError: string | null = null;
  private periodicStatusStopped = false;
  private pendingHighWater = 0;
  private readonly committedForCompaction = new Map<string, { bytes: number; rows: number }>();
  private maxSpoolRows = 0;
  private maxSpoolBytes = 0;
  private maxSpoolAgeMs = 0;
  private finalSpoolRows = 0;
  private readonly selectedVenues: L2Venue[];
  private readonly selectedSymbols: L2Symbol[];
  private readonly loopDelay = process.env.MICROSTRUCTURE_DIAGNOSTICS === "1" ? monitorEventLoopDelay({ resolution: 20 }) : null;
  private readonly eventLoopStart = performance.eventLoopUtilization();
  private gcObserver: PerformanceObserver | null = null;
  private lastGc: { at: number; duration_ms: number; kind: number } | null = null;

  constructor(readonly config: L2CaptureConfig, readonly runId: string, venues: readonly L2Venue[] = config.venues, symbols: readonly L2Symbol[] = config.symbols, readonly hooks?: L2CaptureHooks) {
    if (!/^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$/u.test(runId)) throw new Error("invalid L2 run id");
    const layout = l2Layout(config, runId);
    this.runRoot = layout.runRoot;
    this.datasetRoot = layout.datasetRoot;
    this.spoolRoot = layout.spoolRoot;
    this.owner = new ProcessOwner(`l2:${runId}`);
    const bridge = new PythonBridge(config, this.owner, { directory: path.join(this.runRoot, "diagnostics"), run_id: runId });
    this.writer = new PersistentL2Writer(bridge, this.spoolRoot, this.datasetRoot);
    this.compactionRunner = new IndependentCompactionRunner(bridge, this.datasetRoot);
    this.selectedVenues = [...new Set(venues)];
    this.selectedSymbols = [...new Set(symbols)];
    if (!this.selectedVenues.length || this.selectedVenues.some((venue) => !config.venues.includes(venue))) throw new Error("invalid L2 venue selection");
    if (!this.selectedSymbols.length || this.selectedSymbols.some((symbol) => !config.symbols.includes(symbol))) throw new Error("invalid L2 symbol selection");
    for (const venue of this.selectedVenues) for (const symbol of this.selectedSymbols) {
      const key = laneKey(venue, symbol);
      this.normalizationEvidence.start(key);
      const venueSymbol = venue === "okx" ? `${symbol.slice(0, 3)}-USDT-SWAP` : symbol;
      this.lanes.set(key, {
        venue, symbol, venueSymbol, ordinal: 0n, records: [], checkpoints: [],
        spool: new L2SpoolStore(path.join(this.spoolRoot, key), config.spool.max_batches, Math.floor(config.spool.max_bytes / 6)),
        forensic: new L2ForensicRing(path.join(this.runRoot, "forensic", key)), lastFrame: null, hadLive: false, resyncing: false,
        connectionEstablished: false, subscriptionAcknowledged: false, liveEntries: 0, finalTrustState: "AWAITING_SNAPSHOT", trustedRatio: 0,
        counters: { received_frames: 0, normalized_facts: 0, persisted_facts: 0, sequence_mismatches: 0, checkpoints: 0, forensic_incidents: 0 }
        ,latency: { exact_available_ms: new BoundedMetric(), trusted_view_ms: new BoundedMetric(), exact_to_spool_ms: new BoundedMetric(), parquet_ack_ms: new BoundedMetric() }, tail: []
      });
    }
    if (this.loopDelay) {
      this.loopDelay.enable();
      this.gcObserver = new PerformanceObserver((list) => { for (const entry of list.getEntries()) this.lastGc = { at: Date.now(), duration_ms: entry.duration, kind: Number((entry as PerformanceEntry & { detail?: { kind?: number } }).detail?.kind ?? 0) }; });
      this.gcObserver.observe({ entryTypes: ["gc"] });
    }
  }

  async run(durationMs: number, maxMessages = Number.MAX_SAFE_INTEGER, captureDeadline?: number): Promise<L2CaptureReport> {
    if (!Number.isSafeInteger(durationMs) || durationMs < 1 || durationMs > L2_CAPTURE_MAX_DURATION_MS) throw new Error(`L2 capture duration must be 1-${L2_CAPTURE_MAX_DURATION_MS}ms`);
    admitL2Paths({ ...this.config, venues: this.selectedVenues }, this.runId);
    this.startedAt = Date.now();
    if (captureDeadline !== undefined && (!Number.isSafeInteger(captureDeadline) || captureDeadline <= this.startedAt
      || captureDeadline > this.startedAt + durationMs)) throw new Error("INVALID_CANARY_CAPTURE_WINDOW");
    await Promise.all([...this.lanes.values()].map((lane) => lane.spool.initialize()));
    try { await this.recover(); } catch (error) { await this.fail(error, "startup_recovery"); }
    if (this.failure) { this.maintenanceResult = "NOT_RUN_UNSAFE"; await this.writer.shutdown(); await this.incidentWrite; return this.report(); }
    const flushTimer = setInterval(() => this.enqueue(() => this.flushAll()), this.config.capture.batch_interval_ms);
    const statusTimer = setInterval(() => { void this.writeStatus(true); }, 5_000);
    const compactTimer = setInterval(() => this.scheduleCompaction(false), this.config.compaction.interval_ms);
    const indexTimer = setInterval(() => this.scheduleIndexObservation(), 60_000);
    this.scheduleIndexObservation();
    try {
      await Promise.all(this.selectedVenues.map((venue) => this.runWorker(venue, durationMs, maxMessages, captureDeadline).catch((error) => {
        return this.fail(error, "worker", venue);
      })));
      clearInterval(compactTimer);
      clearInterval(indexTimer);
      clearInterval(statusTimer); this.periodicStatusStopped = true;
      await this.statusQueue;
      this.maintenanceStopping = true;
      await this.eventQueue;
      await this.flushAll();
      await this.landingQueue;
      if (this.failure) throw this.failure;
      for (const lane of this.lanes.values()) if (!lane.connectionEstablished || lane.liveEntries < 1 || lane.counters.normalized_facts < 1) throw new Error(`L2_LIVE_GATE_FAILED:${lane.venue}:${lane.symbol}`);
    } catch (error) {
      await this.fail(error, "capture");
      try { await this.eventQueue; await this.flushAll(); await this.landingQueue; } catch { /* durable spool remains recoverable */ }
    } finally {
      clearInterval(statusTimer); this.periodicStatusStopped = true;
      await this.statusQueue;
      clearInterval(flushTimer); clearInterval(compactTimer);
      clearInterval(indexTimer); this.maintenanceStopping = true; this.finalizing = true;
      await this.compactionTask;
      let durable = !this.unsafeDurability && this.writer.state !== "FAILED" && this.pending.size === 0
        && [...this.lanes.values()].every((lane) => !lane.spoolFailed && !lane.records.length && !lane.checkpoints.length);
      if (durable) {
        try { durable = (await Promise.all([...this.lanes.values()].map(lane => lane.spool.listPending()))).every(batches => batches.length === 0); }
        catch (error) { durable = false; await this.fail(error, "final_spool_audit"); }
      }
      if (durable) {
        // The handoff may itself prepare hours under maintenance boundaries.
        // Wait outside the boundary so it cannot deadlock on this finalizer.
        try {
          await this.hooks?.before_finalize?.();
          await this.atMaintenanceBoundary(() => this.finalizeCompaction());
        } catch (error) {
          this.maintenanceResult = "FAIL"; this.finalizing = false;
          this.maintenanceError = `GENERATION_FINALIZATION_FAILED:${String(error)}`;
          await this.fail(error, "generation_finalization");
        }
      }
      else { this.maintenanceResult = "NOT_RUN_UNSAFE"; this.finalizing = false; }
      await Promise.all([...this.lanes.values()].map((lane) => lane.forensic.flushExpired(Date.now(), true)));
      await this.compactionRunner.stop();
      await this.compactionTask;
      clearInterval(statusTimer);
      await this.writeStatus();
      await this.writer.shutdown();
      this.loopDelay?.disable(); this.gcObserver?.disconnect();
      await this.incidentWrite;
    }
    return this.report();
  }

  ingest(event: WorkerEvent): Promise<void> {
    this.enqueue(() => this.handle(event));
    return this.eventQueue;
  }

  atMaintenanceBoundary<T>(operation: () => Promise<T>): Promise<T> {
    const task = this.maintenanceBarriers.then(async () => {
      this.certificationMaintenance = true;
      try {
        while (this.compactionTask) await this.compactionTask;
        // Drain the already queued prefix once. The immutable closed-hour plan
        // bounds maintenance; future factual landing never waits on its child.
        await this.landingQueue;
        return await operation();
      }
      finally {
        this.recordMaintenanceBoundary();
        this.certificationMaintenance = false;
        if (!this.maintenanceStopping && this.observationAge() >= 60_000) {
          this.scheduleIndexObservation(true);
        }
      }
    });
    this.maintenanceBarriers = task.then(() => {}, () => {});
    return task;
  }

  private enqueue(operation: () => Promise<void>): void {
    this.eventQueue = this.eventQueue.then(async () => { if (!this.unsafeDurability) await operation(); }).catch((error) => {
      return this.fail(error, "event_queue");
    });
  }

  private async runWorker(venue: L2Venue, durationMs: number, maxMessages: number, captureDeadline?: number): Promise<void> {
    const renewable=continuousDeadline();
    let endAt = renewable?.() ?? captureDeadline ?? Date.now() + durationMs;
    const coverage: Array<Record<string, unknown>> = this.workerCoverage[venue] = [];
    const journal = new DiagnosticJournal(path.join(this.runRoot, "transport-diagnostics.jsonl"));
    let attempt = 0;
    while (!this.failure && !this.shutdownRequested && Date.now() < (renewable?.() ?? endAt)) {
      endAt=renewable?.() ?? endAt;
      const start = Date.now();
      this.workerCompletions.delete(venue);
      try {
        await this.runWorkerAttempt(venue, Math.min(86_400_000,Math.max(1, endAt - start)), maxMessages, ++attempt, captureDeadline);
        coverage.push({ attempt, start, terminal_at: Date.now(), result: "PASS" });
        return;
      } catch (error) {
        coverage.push({ attempt, start, terminal_at: Date.now(), result: "FAIL", reason: String(error) });
        this.interruptedVenues.add(venue);
        for (const lane of this.lanes.values()) if (lane.venue === venue) lane.finalTrustState = "UNTRUSTED";
        journal.append({ event_type: "WORKER_COVERAGE_LOST", venue, attempt, requested_deadline: endAt, reason: String(error), result: "FAIL" });
        if (this.failure || this.shutdownRequested) return;
        const base = [1000, 2000, 5000, 15000, 30000, 60000][Math.min(attempt - 1, 5)]!;
        const backoff = Math.min(60000, Math.round(base * (1 + Math.random() * 0.2)));
        const retryAt = Math.min(endAt, Date.now() + backoff);
        journal.append({ event_type: "WS_RECONNECT_SCHEDULED", venue, attempt, backoff_ms: retryAt - Date.now(),
          previous_connection_ids: [...this.lanes.values()].filter(lane => lane.venue === venue).map(lane => lane.lastFrame?.cycle_id ?? null) });
        while (!this.failure && !this.shutdownRequested && Date.now() < retryAt) await delay(Math.min(250, retryAt - Date.now()));
      }
    }
  }

  private async runWorkerAttempt(venue: L2Venue, durationMs: number, maxMessages: number, attempt: number, captureDeadline?: number): Promise<void> {
    const startedAt = Date.now();
    this.workerAttempts.set(venue, attempt);
    if (attempt > 1) for (const symbol of this.selectedSymbols) this.normalizationEvidence.start(`${venue}-${symbol}:${attempt}`);
    const launch = workstationWorkerArgs(this.config.paths.workstation_root, "l2-production-worker-cli");
    const owned = this.owner.spawn(`l2-worker:${venue}`, this.config.paths.node_path, [...launch, "--venue", venue, "--symbols", this.selectedSymbols.join(","), "--duration-ms", String(durationMs), "--max-messages", String(maxMessages)], {
      cwd: this.config.paths.workstation_root, stdio: ["ignore", "pipe", "pipe", "ipc"],
      env: { WS_WORKER_ATTEMPT: String(attempt), V2_HOURLY_BARRIERS: this.hooks ? "1" : undefined, V2_PRODUCER_BARRIER_SCHEMA: this.hooks?.barrier_schema ?? "v2-producer-barrier-v1" }
    });
    this.workerPids.add(owned.owned_pid);
    this.workerChildren.set(owned.owned_pid, owned.child);
    let stderr = "";
    owned.child.stderr?.setEncoding("utf8");
    owned.child.stderr?.on("data", (chunk: string) => { stderr = (stderr + chunk).slice(-1024 * 1024); });
    const lines = createInterface({ input: owned.child.stdout! });
    const journal = new DiagnosticJournal(path.join(this.runRoot, "transport-diagnostics.jsonl"));
    const connections = new Set<string>();
    journal.append({ event_type: "PRODUCER_STARTED", venue, attempt, process_id: owned.owned_pid,
      network_observation: networkObservation(), previous_connection_ids: [...this.lanes.values()]
        .filter(lane => lane.venue === venue).map(lane => lane.lastFrame?.cycle_id ?? null) });
    let queued = 0;
    lines.on("line", (line) => {
      // Persist transport failures before waiting behind factual landing work.
      if (line.includes('"transport_diagnostic"')) {
        try {
          const event = JSON.parse(line) as WorkerEvent;
          if (event.type === "transport_diagnostic") {
            const connection = event.connection_id ?? event.cycle_id;
            if (typeof connection === "string") {
              if (connections.size >= 16 && !connections.has(connection)) connections.delete(connections.values().next().value!);
              connections.add(connection);
            }
            journal.append({ run_id: this.runId, process_id: owned.owned_pid, capability: "L2", ...event });
          }
        } catch (error) { void this.fail(error, "diagnostic_persistence", venue); }
      }
      if (this.failure) {
        // Preserve actual terminal evidence during the grace window without claiming new facts were captured.
        try {
          const event = JSON.parse(line) as WorkerEvent;
          if (["worker_complete", "transport_diagnostic"].includes(event.type)) this.eventQueue = this.eventQueue.then(() => this.handle(event)).catch((error) => this.fail(error, "terminal_evidence", venue));
        } catch { /* original failure remains authoritative */ }
        return;
      }
      queued += 1;
      if (queued > this.config.capture.max_batch_rows * 2) owned.child.stdout?.pause();
      this.enqueue(async () => {
        try { await this.handle(JSON.parse(line) as WorkerEvent); }
        finally { queued -= 1; if (queued < this.config.capture.max_batch_rows) owned.child.stdout?.resume(); }
      });
    });
    const [exitCode, signal] = await once(owned.child, "close") as [number | null, NodeJS.Signals | null];
    this.workerPids.delete(owned.owned_pid);
    this.workerChildren.delete(owned.owned_pid);
    journal.append({ event_type: "PRODUCER_EXIT", venue, attempt, process_id: owned.owned_pid, exit_code: exitCode, signal,
      connection_ids: [...connections], network_observation: networkObservation(),
      disconnect_origin: this.shutdownRequested ? "LOCAL" : exitCode !== 0 || signal ? "WORKER_FAILURE" : "UNKNOWN" });
    await this.eventQueue;
    const completion = this.workerCompletions.get(venue);
    this.workers.push({ venue, exit_code: exitCode, stderr, requested_duration_ms: durationMs,
      started_at: completion?.started_at ?? new Date(startedAt).toISOString(), completed_at: completion?.completed_at ?? new Date().toISOString(),
      elapsed_ms: completion?.elapsed_ms ?? Date.now() - startedAt, completion_reason: completion?.completion_reason ?? "unexpected_internal_completion",
      expected_stop: completion?.expected_stop ?? false, stopReason: completion?.stopReason ?? null });
    if (!this.failure) enforceWorkerCoverage(completion, durationMs, this.selectedSymbols, captureDeadline);
    if (exitCode !== 0) throw new Error(`L2 worker ${venue} failed (${exitCode}): ${stderr.trim()}`);
  }

  private async handle(event: WorkerEvent): Promise<void> {
    if (event.type === "hourly_barrier") {
      if (!this.hooks || event.schema_version !== (this.hooks.barrier_schema ?? "v2-producer-barrier-v1")) throw new Error("unexpected V2 barrier");
      await this.flushAll();
      await this.landingQueue;
      await this.hooks.on_barrier({ ...event, result: event.schema_version === "v2-producer-barrier-v1" && this.interruptedVenues.has(String(event.producer).split(":")[0] as L2Venue) ? "FAIL" : event.result, durable_barrier: !this.failure && this.pending.size === 0 ? "PASS" : "FAIL" });
      return;
    }
    if (event.type === "transport_diagnostic") {
      const counters = this.transport.get(String(event.venue)) ?? { transport_interruptions: 0, reconnect_attempts: 0, successful_reconnects: 0, failed_recovery_episodes: 0 };
      if (event.event_type === "WS_RECONNECT_SCHEDULED") counters.transport_interruptions += 1;
      if (event.event_type === "WS_RECONNECT_ATTEMPT") counters.reconnect_attempts += 1;
      if (event.event_type === "SOURCE_RECOVERY" && event.result === "RECOVERED") counters.successful_reconnects += 1;
      if (event.event_type === "SOURCE_RECOVERY" && event.result === "FAILED") counters.failed_recovery_episodes += 1;
      if (event.event_type === "NORMALIZATION_REJECTED") {
        this.normalizationEvidence.observe(this.normalizationSource(String(event.venue), String(event.symbol)), event.normalization_count);
        this.normalizationRejections = this.normalizationEvidence.summary().count;
      }
      this.transport.set(String(event.venue), counters);
      return;
    }
    if (event.type === "fact") return this.handleFact(event);
    if (event.type === "checkpoint") return this.handleCheckpoint(event);
    if (event.type === "control") return this.handleControl(event);
    if (event.type === "raw") {
      const lane = this.lane(event.venue, event.symbol);
      lane.counters.received_frames += 1;
      await lane.forensic.record({ at: Number(event.receivedTime), venue: lane.venue, cycle_id: String(event.cycleId), raw: String(event.raw) });
      return;
    }
    if (event.type === "incident") {
      const lane = this.lane(event.venue, event.symbol);
      try { lane.forensic.trigger(String(event.reason), Number(event.at)); lane.counters.forensic_incidents += 1; } catch { /* non-forensic rejection */ }
      return;
    }
    if (event.type === "worker_fatal") return; // Exit/coverage evidence triggers the venue restart; storage errors still fail capture.
    if (event.type === "worker_complete") {
      this.workerCompletions.set(event.venue as L2Venue, event);
      const report = event.l2 as { venues?: Array<Record<string, unknown>> };
      for (const item of report.venues ?? []) {
        const lane = this.lane(item.venue, item.symbol);
        this.normalizationEvidence.finish(this.normalizationSource(String(item.venue), String(item.symbol)), item.normalizationRejected);
        this.normalizationRejections = this.normalizationEvidence.summary().count;
        lane.connectionEstablished = item.connectionEstablished === true;
        lane.subscriptionAcknowledged = item.subscriptionAcknowledged === true;
        lane.liveEntries = Number(item.liveEntries ?? 0);
        lane.finalTrustState = String(item.finalTrustState ?? "UNKNOWN");
        lane.trustedRatio = Number(item.postFirstLiveTrustedRatio ?? 0);
        lane.sourceCoverage = { first_live_at: item.firstLiveAt, last_received_frame_time: item.lastBookFrameAt,
          total_live_ms: item.totalLiveMs, total_non_live_ms: item.totalNonLiveMs, longest_source_gap_ms: item.longestSourceGapMs,
          terminal_reason: event.completion_reason };
      }
      return;
    }
  }

  private async handleFact(event: WorkerEvent): Promise<void> {
    const fact = event.fact as unknown as WorkerFact;
    const lane = this.lane(fact.venue, fact.symbol);
    const frame = frameFromWorker(fact, this.next(lane));
    lane.records.push(frame);
    lane.lastFrame = frame;
    lane.counters.normalized_facts += 1;
    const exactLatency = Number(event.exact_available_latency_ms);
    const trustedLatency = event.trusted_view_latency_ms === null ? null : Number(event.trusted_view_latency_ms);
    lane.latency.exact_available_ms.observe(exactLatency);
    if (trustedLatency !== null) lane.latency.trusted_view_ms.observe(trustedLatency);
    const diagnostic = event.diagnostic as Partial<{ raw_payload_bytes: number; normalization_us: number; apply_us: number; trusted_topn_us: number;
      worker_event_loop_delay_max_ms: number | null; worker_event_loop_utilization: { idle: number; active: number; utilization: number }; worker_gc_pause_ms: number | null;
      worker_gc_kind: number | null; worker_cpu: { user: number; system: number } | null }> | undefined;
    recordTopK(lane.tail, {
      venue: fact.venue, symbol: fact.symbol, cycleId: fact.cycleId, localFrameOrdinal: fact.localFrameOrdinal ?? frame.local_frame_ordinal,
      received_time: Number(fact.receivedTime), available_time: Number(fact.availableTime), trusted_view_latency_ms: trustedLatency,
      exact_available_latency_ms: exactLatency, raw_payload_bytes: Number(diagnostic?.raw_payload_bytes ?? 0),
      changed_bid_levels: fact.bids.length, changed_ask_levels: fact.asks.length,
      normalization_us: Number(diagnostic?.normalization_us ?? 0), apply_us: Number(diagnostic?.apply_us ?? 0), trusted_topn_us: Number(diagnostic?.trusted_topn_us ?? 0),
      event_loop_delay_max_ms: diagnostic?.worker_event_loop_delay_max_ms ?? (this.loopDelay ? Number(this.loopDelay.max) / 1e6 : null),
      event_loop_utilization: diagnostic?.worker_event_loop_utilization ?? null,
      gc_pause_ms: diagnostic?.worker_gc_pause_ms ?? (this.lastGc && Date.now() - this.lastGc.at <= 1_000 ? this.lastGc.duration_ms : null),
      gc_kind: diagnostic?.worker_gc_kind ?? (this.lastGc && Date.now() - this.lastGc.at <= 1_000 ? this.lastGc.kind : null), worker_cpu: diagnostic?.worker_cpu ?? null,
      compactor_active: Boolean(this.compactionRunner.active)
    });
    const result = event.result as { accepted?: boolean; reason?: string | null; trustBefore?: string; trustAfter?: string };
    lane.finalTrustState = String(result.trustAfter ?? lane.finalTrustState);
    lane.sourceCoverage = { ...lane.sourceCoverage, last_received_frame_time: frame.received_time,
      first_live_at: lane.sourceCoverage?.first_live_at ?? (result.trustAfter === "LIVE" ? frame.available_time : null), parent_observed_at: Date.now() };
    if (!result.accepted && result.reason) {
      if (result.reason === "SEQUENCE_MISMATCH") lane.counters.sequence_mismatches += 1;
      try { lane.forensic.trigger(result.reason, frame.available_time); lane.counters.forensic_incidents += 1; } catch { /* non-forensic rejection */ }
      lane.records.push(makeControl(controlInput(lane, frame.cycle_id, this.next(lane), "RESYNC_START", frame.available_time, result.reason, frame.source_frame_id)));
      lane.resyncing = true;
    }
    if (result.trustAfter === "LIVE" && result.trustBefore !== "LIVE" && fact.venue !== "binance") {
      lane.records.push(makeControl(controlInput(lane, frame.cycle_id, this.next(lane), lane.resyncing ? "RESYNC_COMPLETE" : "BOOTSTRAP_COMPLETE", frame.available_time, null, frame.source_frame_id)));
      lane.hadLive = true;
      lane.resyncing = false;
      lane.liveEntries += 1;
    }
    if (lane.records.length >= this.config.capture.max_batch_rows) await this.flushLane(lane);
  }

  private async handleControl(event: WorkerEvent): Promise<void> {
    const lane = this.lane(event.venue, event.symbol);
    const raw = String(event.control);
    const type: L2ControlEventType = raw === "connect" ? "CONNECT" : raw === "disconnect" ? "DISCONNECT" : raw === "bootstrap_start" ? (lane.hadLive ? "RESYNC_START" : "BOOTSTRAP_START") : (lane.resyncing ? "RESYNC_COMPLETE" : "BOOTSTRAP_COMPLETE");
    lane.records.push(makeControl(controlInput(lane, String(event.cycleId), this.next(lane), type, Number(event.at), null, lane.lastFrame?.source_frame_id ?? null)));
    if (type === "CONNECT") { lane.connectionEstablished = true; if (lane.venue === "binance") lane.subscriptionAcknowledged = true; }
    if (type === "BOOTSTRAP_COMPLETE" || type === "RESYNC_COMPLETE") { lane.hadLive = true; lane.resyncing = false; lane.liveEntries += 1; lane.finalTrustState = "LIVE"; }
    if (type === "DISCONNECT") { lane.finalTrustState = "UNTRUSTED"; lane.resyncing = lane.hadLive; }
    if (type === "RESYNC_START") { lane.resyncing = true; lane.finalTrustState = "RESYNCING"; }
  }

  private async handleCheckpoint(event: WorkerEvent): Promise<void> {
    const fact = event.fact as unknown as WorkerFact;
    const lane = this.lane(fact.venue, fact.symbol);
    const frame = lane.lastFrame;
    if (lane.finalTrustState !== "LIVE" || !frame || frame.cycle_id !== fact.cycleId || frame.local_frame_ordinal !== fact.localFrameOrdinal) return;
    const view = event.view as { latestReceivedTime: string; latestAvailableTime: string; latestNativeIntegrity: Record<string, string>; bids: Array<{ priceText: string; sizeText: string }>; asks: Array<{ priceText: string; sizeText: string }> };
    const checkpoint = makeCheckpoint({
      venue: lane.venue, market_type: "perpetual", symbol: lane.symbol, venue_symbol: lane.venueSymbol, cycle_id: frame.cycle_id,
      checkpoint_time: Number(view.latestAvailableTime), source_frame_id: frame.source_frame_id, source_fact_content_hash: frame.fact_content_hash,
      source_stream_ordinal: frame.stream_ordinal, latest_received_time: Number(view.latestReceivedTime), latest_available_time: Number(view.latestAvailableTime),
      native_sequence_watermark: nativeWatermark(view.latestNativeIntegrity),
      bid_prices: view.bids.map((level) => level.priceText), bid_sizes: view.bids.map((level) => level.sizeText),
      ask_prices: view.asks.map((level) => level.priceText), ask_sizes: view.asks.map((level) => level.sizeText)
    }, "LIVE");
    if (checkpoint) { lane.checkpoints.push(checkpoint); lane.counters.checkpoints += 1; }
  }

  private async flushAll(): Promise<void> { for (const lane of this.lanes.values()) await this.flushLane(lane); }

  private async flushLane(lane: Lane): Promise<void> {
    if (!lane.records.length || lane.spoolFailed) return;
    const records = lane.records.splice(0);
    const checkpoints = lane.checkpoints.splice(0);
    let batch: L2SpoolBatch;
    try { batch = await lane.spool.finalize(records, checkpoints); }
    catch (error) {
      lane.records.unshift(...records); lane.checkpoints.unshift(...checkpoints);
      lane.spoolFailed = true; // A failed durability response is ambiguous; do not create a second batch on shutdown.
      await this.fail(error, "spool_finalize", laneKey(lane.venue, lane.symbol));
      throw error;
    }
    lane.latency.exact_to_spool_ms.observe(Math.max(0, Date.now() - Math.max(...records.map((record) => record.schema_version === "exact-l2-frame-v1" ? record.available_time : record.observed_time))));
    this.scheduleLanding(lane, batch, records.filter((record) => record.schema_version === "exact-l2-frame-v1").length, records);
  }

  private scheduleLanding(lane: Lane, batch: L2SpoolBatch, exactRows = batch.rows, records: L2AuthoritativeRecord[] = []): void {
    if (this.pending.has(batch.batch_id)) return;
    this.pending.set(batch.batch_id, { ...batch, lane: laneKey(lane.venue, lane.symbol) });
    this.pendingHighWater = Math.max(this.pendingHighWater, this.pending.size);
    this.landingQueue = this.landingQueue.then(async () => {
      const started = process.hrtime.bigint();
      const [output] = await this.writer.writeSegments([batch.path], `l2:${lane.venue}:${lane.symbol}`);
      if (!output || output.rows_written !== batch.rows) throw new Error("L2 landing row mismatch");
      this.lastCommitMarker = output.commit_marker;
      if (this.hooks && !records.length) records = (await readJson<{ records: L2AuthoritativeRecord[] }>(batch.path)).records;
      await this.hooks?.on_landed(records, { ...output });
      await lane.spool.acknowledge(batch, output);
      this.pending.delete(batch.batch_id);
      this.lastAck = { at: Date.now(), lane: laneKey(lane.venue, lane.symbol), batch_id: batch.batch_id, commit_marker: output.commit_marker };
      this.lastLaneAck.set(laneKey(lane.venue, lane.symbol), {at: Number(this.lastAck.at), record: records.length ? records.reduce((latest, r) => Math.max(latest, r.schema_version === 'exact-l2-frame-v1' ? r.available_time : r.observed_time), -Infinity) : null});
      for (const file of output.files) {
        const key = path.dirname(file.relative_path);
        const pending = this.committedForCompaction.get(key) ?? { bytes: 0, rows: 0 };
        pending.bytes += file.byte_size;
        pending.rows += file.row_count;
        this.committedForCompaction.set(key, pending);
      }
      lane.latency.parquet_ack_ms.observe(Number(process.hrtime.bigint() - started) / 1e6);
      lane.counters.persisted_facts += exactRows;
    }).catch((error) => this.fail(error, "landing_or_ack", laneKey(lane.venue, lane.symbol), batch));
  }

  private async recover(): Promise<void> {
    for (const lane of this.lanes.values()) for (const batch of await lane.spool.listPending()) this.scheduleLanding(lane, batch);
    await this.landingQueue;
  }

  private scheduleCompaction(force: boolean): void {
    if (this.maintenanceStopping || this.certificationMaintenance) return;
    const hour = Math.floor(Date.now() / 3_600_000);
    if (!force && !this.compactionDue && hour === this.lastCompactionHour && ![...this.committedForCompaction.values()].some((item) => item.bytes >= this.config.compaction.target_bytes || item.rows >= this.config.compaction.target_rows)) return;
    if (this.compactionTask) { this.compactionRunner.skippedBusy += 1; return; }
    if (!this.compactionDue) this.compactionContinuations = 0;
    this.compactionDue = false;
    const selected = new Map([...this.committedForCompaction].map(([key, value]) => [key, { ...value }]));
    const start = this.progress();
    this.compactionTask = this.compactionRunner.compact(this.config.compaction.target_bytes, this.config.compaction.target_rows, force).then((result) => {
      this.compaction = result;
      this.lastCompactionHour = hour;
      this.compactionDue = result.compactions > 0 && (result.eligible_group_count ?? 0) > (result.selected_group_count ?? 0)
        && ++this.compactionContinuations < 16;
      // Subtract only the pre-invocation budget; keep newly landed work eligible.
      for (const [key, before] of selected) {
        const current = this.committedForCompaction.get(key);
        if (!current) continue;
        const remainder = { bytes: Math.max(0, current.bytes - before.bytes), rows: Math.max(0, current.rows - before.rows) };
        if (remainder.bytes || remainder.rows) this.committedForCompaction.set(key, remainder);
        else this.committedForCompaction.delete(key);
      }
    }).catch((error) => {
      this.maintenanceResult = "DEGRADED";
      this.maintenanceError = error instanceof Error ? error.message : String(error);
      this.activeIndex.failure_count = (this.activeIndex.failure_count ?? 0) + 1;
      /* runner retains failure evidence; maintenance cannot stop landing */
    }).finally(async () => {
      this.recordMaintenanceBoundary();
      try {
        await mkdir(this.runRoot, { recursive: true });
        await appendFile(path.join(this.runRoot, "compactions.jsonl"), `${JSON.stringify({ force, start, end: this.progress(), ...this.compactionRunner.last })}\n`);
      } catch (error) {
        // Surface evidence-write failure in status without stopping healthy landing.
        if (this.compactionRunner.last) this.compactionRunner.last.error = `COMPACTION_EVIDENCE_FAILED:${String(error)}`;
      } finally { this.releaseMaintenance(true); }
    });
  }

  private releaseMaintenance(childFinished = false): void {
    this.compactionTask = undefined;
    if (childFinished) {
      if (!this.maintenanceStopping && (this.compactionDue || this.activeIndex.consecutive_skips > 0) && this.observationAge() >= 60_000) {
        this.scheduleIndexObservation(true);
        return;
      }
    }
    if (this.compactionDue && !this.maintenanceStopping) this.scheduleCompaction(false);
  }

  private observationAge(): number {
    const observed = Date.parse(this.activeIndex.observed_at);
    return Math.max(0, Date.now() - (Number.isFinite(observed) ? observed : this.startedAt || Date.now()));
  }

  private recordMaintenanceBoundary(): void {
    this.maintenanceIdleAt = Date.now();
    this.activeIndex.consecutive_compaction_children = (this.activeIndex.consecutive_compaction_children ?? 0) + 1;
    this.activeIndex.max_consecutive_compaction_children_without_observer = Math.max(this.activeIndex.max_consecutive_compaction_children_without_observer ?? 0, this.activeIndex.consecutive_compaction_children);
  }

  private updateObservationFreshness(): void {
    const age = this.observationAge();
    const previous = this.activeIndex.freshness;
    const maintenanceFailed = this.compactionRunner.health === "FAILED" || this.maintenanceResult === "FAIL";
    const deferred = Boolean(this.compactionRunner.active || this.certificationMaintenance) && !maintenanceFailed;
    const idleAge = deferred ? 0 : Math.min(age, Math.max(0, Date.now() - this.maintenanceIdleAt));
    const freshness = maintenanceFailed || this.activeIndex.last_error ? "FAILED"
      : age <= 180_000 ? "FRESH" : deferred ? "DEFERRED_BY_MAINTENANCE"
        : idleAge > 60_000 && age > 240_000 ? "STALE_WHILE_IDLE" : "POST_MAINTENANCE_GRACE";
    Object.assign(this.activeIndex, { last_successful_observation_at: this.activeIndex.observed_at,
      raw_observation_age_ms: age, max_raw_observation_age_ms: Math.max(this.activeIndex.max_raw_observation_age_ms ?? 0, age),
      max_observation_age_ms: Math.max(this.activeIndex.max_observation_age_ms ?? 0, age),
      max_idle_stale_age_ms: Math.max(this.activeIndex.max_idle_stale_age_ms ?? 0, age > 180_000 ? idleAge : 0),
      alert_threshold_ms: 180_000, post_maintenance_grace_ms: 60_000, freshness,
      maintenance_failure: maintenanceFailed ? "MAINTENANCE_FAILED" : null });
    if (freshness === "STALE_WHILE_IDLE" && previous !== freshness) this.activeIndex.stale_while_idle_count = (this.activeIndex.stale_while_idle_count ?? 0) + 1;
    if (freshness === "FAILED") this.activeIndex.failure_count = (this.activeIndex.failure_count ?? 0) + 1;
  }

  private scheduleIndexObservation(boundaryTurn = false): void {
    if (this.certificationMaintenance && !boundaryTurn) return;
    if (this.maintenanceStopping && !boundaryTurn) return;
    if (!boundaryTurn && this.lastObservationWasBoundary && this.activeIndex.observed_at && this.observationAge() < 60_000) return;
    this.activeIndex.attempts = (this.activeIndex.attempts ?? 0) + 1;
    this.updateObservationFreshness();
    if (this.compactionTask || this.compactionRunner.active || (this.compactionDue && !boundaryTurn)) {
      this.activeIndex.consecutive_skips = (this.activeIndex.consecutive_skips ?? 0) + 1;
      this.activeIndex.max_consecutive_skips = Math.max(this.activeIndex.max_consecutive_skips ?? 0, this.activeIndex.consecutive_skips);
      this.activeIndex = { ...this.activeIndex, lifecycle: this.activeIndex.freshness === "DEFERRED_BY_MAINTENANCE" ? "DEFERRED_BY_MAINTENANCE" : "SKIPPED_BUSY", skipped_busy: this.activeIndex.skipped_busy + 1 };
      return;
    }
    this.activeIndex = { ...this.activeIndex, lifecycle: "ACTIVE" };
    this.lastObservationWasBoundary = boundaryTurn;
    const started = performance.now();
    this.compactionTask = new PythonBridge(this.config, this.owner, { directory: path.join(this.runRoot, "diagnostics"), run_id: this.runId }).runModule(
      "backtest.discovery.data.l2_index_observer", [this.datasetRoot], "l2-index-observer", 120_000
    ).then((snapshot) => {
      if (snapshot.lifecycle === "SKIPPED_BUSY") {
        this.activeIndex = { ...this.activeIndex, lifecycle: "SKIPPED_BUSY", skipped_busy: this.activeIndex.skipped_busy + 1 };
      } else {
        if (snapshot.authority !== "DERIVED / REBUILDABLE" || snapshot.health !== "HEALTHY" || !snapshot.observed_at)
          throw new Error("invalid index observation");
        const runtime = performance.now() - started;
        this.activeIndex = { ...this.activeIndex, ...snapshot, last_error: null, consecutive_compaction_children: 0, success: (this.activeIndex.success ?? 0) + 1, consecutive_skips: 0, index_runtime_ms: snapshot.last_runtime_ms,
          last_runtime_ms: runtime, max_runtime_ms: Math.max(this.activeIndex.max_runtime_ms ?? 0, runtime) };
      }
    }).catch((error) => {
      this.activeIndex = { ...this.activeIndex, lifecycle: "FAILED", health: "DEGRADED", last_error: String(error).slice(0, 1000) };
    }).finally(() => { this.updateObservationFreshness(); this.releaseMaintenance(); });
  }

  private async finalizeCompaction(): Promise<void> {
    const start = this.progress();
    this.finalizing = true;
    try {
      await this.writeStatus();
      this.compaction = await this.compactionRunner.finalize(this.config.compaction.target_bytes, this.config.compaction.target_rows, 4, async (result) => {
        this.recordMaintenanceBoundary();
        await appendFile(path.join(this.runRoot, "finalizer-invocations.jsonl"), `${JSON.stringify({ ...this.compactionRunner.last, result })}\n`);
        if (this.observationAge() >= 60_000 || result.maintenance_quiescent) {
          this.scheduleIndexObservation(true);
          await this.compactionTask;
        }
        await this.writeStatus();
      });
      this.maintenanceResult = "PASS";
      this.maintenanceError = null;
    } catch (error) {
      this.maintenanceResult = "FAIL";
      this.maintenanceError = error instanceof Error ? error.message : String(error);
      if (this.compactionRunner.last?.error) {
        try { await appendFile(path.join(this.runRoot, "finalizer-invocations.jsonl"), `${JSON.stringify(this.compactionRunner.last)}\n`); }
        catch (publicationError) { this.maintenanceError += `; COMPACTION_EVIDENCE_FAILED:${String(publicationError)}`; }
      }
    } finally {
      this.finalizing = false;
    }
    try {
      await mkdir(this.runRoot, { recursive: true });
      await appendFile(path.join(this.runRoot, "compactions.jsonl"), `${JSON.stringify({ force: true, finalization: true, start, end: this.progress(), finalization_result: this.compaction, ...this.compactionRunner.last })}\n`);
    } catch (error) {
      this.maintenanceResult = "FAIL";
      this.maintenanceError = `COMPACTION_EVIDENCE_FAILED:${String(error)}`;
    }
  }

  private progress() {
    const loopMax = this.loopDelay ? Number(this.loopDelay.max) / 1e6 : null;
    const runtime = performance.eventLoopUtilization(this.eventLoopStart);
    this.loopDelay?.reset();
    return { at: Date.now(), persisted_rows: [...this.lanes.values()].reduce((sum, lane) => sum + lane.counters.persisted_facts, 0),
      pending_batches: this.pending.size, landing_ack_count: this.writer.requestsServed, landing_pid: this.writer.pid,
      landing_rss_bytes: this.writer.pythonMetrics?.rss_bytes ?? null, landing_metrics: this.writer.pythonMetrics ?? null,
      node_runtime: { event_loop_delay_max_ms: loopMax, event_loop_utilization: runtime } };
  }

  private async writeStatus(periodic = false): Promise<void> {
    if (periodic && this.periodicStatusStopped) return;
    const publication = this.statusQueue.then(async () => {
      if (periodic && this.periodicStatusStopped) return;
      await this.publishStatus();
    });
    this.statusQueue = publication.catch(() => {});
    try { await publication; }
    catch (error) {
      if (error instanceof Error && ["L2_STORAGE_SAFETY_FAILED", "L2_BACKPRESSURE_FAILED"].includes(error.message)) {
        if (!this.failure) await this.fail(error, "storage_safety");
      } else this.statusError ??= String(error).slice(0, 1000);
    }
  }

  private async publishStatus(): Promise<void> {
    this.updateObservationFreshness();
    const pending = [...this.pending.values()];
    const statuses = [...this.lanes.values()].map((lane) => ({ lane, status: pending.filter((batch) => batch.lane === laneKey(lane.venue, lane.symbol)) }));
    const spoolBytes = statuses.reduce((sum, item) => sum + item.status.reduce((part, batch) => part + batch.bytes, 0), 0);
    const spoolRows = statuses.reduce((sum, item) => sum + item.status.reduce((part, batch) => part + batch.rows, 0), 0);
    const oldest = pending.reduce((age, batch) => Math.max(age, Date.now() - batch.created_at), 0);
    this.maxSpoolBytes = Math.max(this.maxSpoolBytes, spoolBytes);
    this.maxSpoolRows = Math.max(this.maxSpoolRows, spoolRows);
    this.maxSpoolAgeMs = Math.max(this.maxSpoolAgeMs, oldest);
    this.finalSpoolRows = spoolRows;
    const created = statuses.flatMap((item) => item.status.map((batch) => batch.path));
    const state = spoolBytes >= this.config.spool.failed_bytes || oldest >= this.config.spool.failed_age_ms || this.writer.state === "FAILED" ? "FAILED"
      : spoolBytes >= this.config.spool.degraded_bytes || oldest >= this.config.spool.degraded_age_ms ? "DEGRADED" : "HEALTHY";
    await mkdir(this.runRoot, { recursive: true });
    const disk = await statfs(this.runRoot);
    const freeBytes = disk.bavail * disk.bsize;
    const storageFailed = freeBytes < (this.config.storage?.minimum_free_bytes ?? 5 * 1024 ** 3);
    await atomicReplaceJson(path.join(this.runRoot, "status.json"), { landing_health: state, compaction_health: this.compactionRunner.health,
      capture_state: this.failure ? "CAPTURE_ABORTED" : this.maintenanceStopping ? "CAPTURE_COMPLETE" : "RUNNING",
      capture_result: this.failure || this.interruptedVenues.size ? "FAIL" : this.maintenanceStopping ? "PASS" : "PENDING",
      capture_error: this.failure?.message ?? null, capture_failed_at: this.captureFailedAt,
      maintenance_result: this.maintenanceResult, normalization_rejections: this.normalizationRejections,
      observability_result: this.statusError || this.activeIndex.stale_while_idle_count || this.activeIndex.failure_count ? "FAIL" : "PASS",
      observability_error: this.statusError,
      maintenance_state: this.finalizing ? "FINALIZING" : this.maintenanceStopping ? this.maintenanceResult : "PERIODIC",
      transport: Object.fromEntries(this.selectedVenues.map((venue) => [venue, this.transport.get(venue) ?? { transport_interruptions: 0, reconnect_attempts: 0, successful_reconnects: 0, failed_recovery_episodes: 0 }])),
      active_index: this.activeIndex,
      worker_coverage: this.workerCoverage,
      status_iterations: ++this.statusIterations, hot_status_pending_filesystem_reads: 0, pending_ledger_high_water: this.pendingHighWater,
      spool_observation: [...this.lanes.values()].map((lane) => ({ lane: laneKey(lane.venue, lane.symbol), ...lane.spool.observation })),
      compaction_active: Boolean(this.compactionRunner.active), compaction_pid: this.compactionRunner.pid ?? null,
      compaction_started_at: this.compactionRunner.startedAt, compaction_skipped_busy: this.compactionRunner.skippedBusy,
      compaction_error: this.compactionRunner.last?.error ?? null, disk_free_bytes: freeBytes,
      health_reason: storageFailed ? "STORAGE_SAFETY_FAILED" : state !== "HEALTHY" ? "LANDING_BACKPRESSURE" : this.compactionRunner.health !== "HEALTHY" ? "COMPACTION_MAINTENANCE_DEGRADED" : null,
      last_persisted_time: this.lastAck?.at ?? null, last_successful_ack: this.lastAck,
      ...this.progress(), node_memory: process.memoryUsage(), updated_at: new Date().toISOString(), backpressure: state, spool_rows: spoolRows, spool_bytes: spoolBytes, oldest_spool_age_ms: oldest, pending_parts: created.length, writer_state: this.writer.state, writer_restarts: Math.max(0, this.writer.spawnCount - 1), lanes: statuses.map(({ lane, status }) => ({ venue: lane.venue, symbol: lane.symbol, ...this.sourceHealth(lane),
        trust_state: this.failure ? "CAPTURE_ABORTED" : lane.finalTrustState, last_observed_trust_state: lane.finalTrustState,
        last_persisted_time: this.lastLaneAck.get(laneKey(lane.venue, lane.symbol))?.at ?? null,
        last_persisted_record: this.lastLaneAck.get(laneKey(lane.venue, lane.symbol))?.record ?? null,
        connection_established: lane.connectionEstablished, subscription_acknowledged: lane.subscriptionAcknowledged,
        live_entries: lane.liveEntries, source_coverage: lane.sourceCoverage ?? null, last_event: lane.lastFrame?.received_time ?? null,
        latency: { trusted_view_ms: lane.latency.trusted_view_ms.summary() }, spool_pending_parts: status.length, forensic: lane.forensic.snapshot(), ...lane.counters })) });
    if (storageFailed) throw new Error("L2_STORAGE_SAFETY_FAILED");
    if (state === "FAILED") throw new Error("L2_BACKPRESSURE_FAILED");
  }

  private lane(venue: unknown, symbol: unknown): Lane {
    const lane = this.lanes.get(laneKey(String(venue) as L2Venue, String(symbol) as L2Symbol));
    if (!lane) throw new Error(`unknown L2 lane ${String(venue)}|${String(symbol)}`);
    return lane;
  }

  private next(lane: Lane): string { lane.ordinal += 1n; return String(lane.ordinal); }

  private stopWorkers(): void {
    if (this.shutdownRequested) return;
    this.shutdownRequested = true;
    for (const [pid, child] of this.workerChildren) {
      if (!this.owner.isOwned(pid)) continue;
      child.stdout?.resume();
      if (child.connected) child.send({ type: "capture_abort", reason: this.failure?.message }, () => {});
      setTimeout(() => { if (this.owner.isOwned(pid)) this.owner.stopExact(pid, "SIGKILL"); }, 2_000).unref();
    }
  }

  deadlineStop(): void {
    for (const pid of this.workerPids) if (this.owner.isOwned(pid)) this.owner.stopExact(pid, "SIGUSR2");
  }

  async requestStop(): Promise<void> {
    await this.fail(new Error("CAPTURE_INTERRUPTED"), "capture");
  }

  private async fail(error: unknown, operation: string, lane: string | null = null, batch?: L2SpoolBatch): Promise<void> {
    if (["write_status", "final_status"].includes(operation)) { this.statusError ??= String(error).slice(0, 1000); return; }
    if (!["worker", "capture", "terminal_evidence"].includes(operation)) this.unsafeDurability = true;
    if (this.failure) return this.incidentWrite;
    const original = error instanceof Error ? error : new Error(String(error));
    this.failure = original;
    if (this.unsafeDurability) this.hooks?.on_fatal?.(original);
    this.periodicStatusStopped = true;
    this.captureFailedAt = new Date().toISOString();
    const e = original as NodeJS.ErrnoException;
    const pending = [...this.pending.values()];
    const incident = { timestamp: new Date().toISOString(), event: "CAPTURE_ABORT", capture_state: "CAPTURE_ABORTED", operation, lane,
      batch_id: batch?.batch_id ?? null, path: e.path ?? batch?.path ?? null, code: e.code ?? null, errno: e.errno ?? null,
      syscall: e.syscall ?? null, message: original.message, stack: original.stack ?? null, pending_ledger: pending,
      writer_state: this.writer.state, writer_pid: this.writer.pid ?? null, landing_request_count: this.writer.requestsServed,
      spool_rows: pending.reduce((sum, b) => sum + b.rows, 0), spool_bytes: pending.reduce((sum, b) => sum + b.bytes, 0),
      last_successful_ack: this.lastAck, last_commit_marker: this.lastCommitMarker, lanes: [...this.lanes.values()].map((item) => ({ lane: laneKey(item.venue, item.symbol),
        last_observed_trust_state: item.finalTrustState, final_trust_state: "CAPTURE_ABORTED", source_coverage: item.sourceCoverage ?? null, ...item.counters })) };
    this.incidentWrite = (async () => {
      try { await atomicReplaceJson(path.join(this.runRoot, "storage-fatal-incident.json"), incident); } catch { /* best effort: never replace the original error */ }
    })();
    this.stopWorkers();
    try { await this.writeStatus(); } catch { /* Preserve the original failure. */ }
    await this.incidentWrite;
  }

  private normalizationSource(venue: string, symbol: string) {
    const attempt = this.workerAttempts.get(venue as L2Venue) ?? 1;
    return `${venue}-${symbol}${attempt > 1 ? `:${attempt}` : ""}`;
  }

  private sourceHealth(lane: Lane) {
    const key = laneKey(lane.venue, lane.symbol);
    let health = this.laneHealth.get(key);
    if (!health) { health = new LaneHealth(this.startedAt || Date.now()); this.laneHealth.set(key, health); }
    const last = lane.sourceCoverage?.last_received_frame_time;
    const lastFact = typeof last === "number" && Number.isFinite(last) ? last : null;
    return health.snapshot(!this.failure && lane.finalTrustState === "LIVE" && lastFact !== null && Date.now() - lastFact < 20_000, lastFact);
  }

  private report(): L2CaptureReport {
    const captureResult = this.failure || this.interruptedVenues.size ? "FAIL" : "PASS";
    const observabilityResult = this.statusError || this.activeIndex.stale_while_idle_count || this.activeIndex.failure_count ? "FAIL" : "PASS";
    const normalization = this.normalizationEvidence.summary();
    const sequenceBlockers = sequenceIntegrityBlockers([...this.lanes.values()].map(lane => lane.counters));
    const accountingResult = captureResult === "PASS" && this.maintenanceResult === "PASS" && normalization.state === "KNOWN_ZERO" && observabilityResult === "PASS" && sequenceBlockers.length === 0 ? "PASS" : "FAIL";
    const readinessResult = accountingResult === "PASS" ? "PENDING_VALIDATION" : "FAIL";
    return {
      ...{ normalization_rejections: this.normalizationRejections, readiness_blockers: [...(this.normalizationRejections ? ["SOURCE_NORMALIZATION_REJECTIONS"] : []), ...sequenceBlockers], transport: Object.fromEntries(this.transport), active_index: this.activeIndex },
      schema_version: "l2-capture-report-v1", run_id: this.runId, result: accountingResult === "PASS" ? "PASS" : "FAILED",
      ...{ accounting_result: accountingResult, normalization_evidence: normalization, normalization_result: normalization.state === "KNOWN_ZERO" ? "PASS" : "FAIL" },
      ...{ observability_result: observabilityResult, observability_error: this.statusError },
      capture_result: captureResult, maintenance_result: this.maintenanceResult, readiness_result: readinessResult, duration_ms: Date.now() - this.startedAt,
      ...{ worker_coverage: this.workerCoverage },
      workers: this.workers, lanes: [...this.lanes.values()].map((lane) => ({ venue: lane.venue, symbol: lane.symbol, source_coverage: lane.sourceCoverage, connected: lane.connectionEstablished, subscription_acknowledged: lane.subscriptionAcknowledged, live_entries: lane.liveEntries, final_trust_state: this.failure ? "CAPTURE_ABORTED" : lane.finalTrustState, last_observed_trust_state: lane.finalTrustState, capture_aborted: Boolean(this.failure), trusted_ratio: lane.trustedRatio, forensic: lane.forensic.snapshot(), ...lane.counters, latency: Object.fromEntries(Object.entries(lane.latency).map(([name, values]) => [name, values.summary()])), tail_latency_top_k: lane.tail })),
      writer: { state: this.writer.state, starts: this.writer.spawnCount, restarts: Math.max(0, this.writer.spawnCount - 1), requests: this.writer.requestsServed, rss_bytes: this.writer.pythonMetrics?.rss_bytes ?? null, metrics: this.writer.pythonMetrics ?? null },
      ...{ compaction_health: this.compactionRunner.health, compaction_process: this.compactionRunner.last },
      compaction: this.compaction, error: this.failure?.message ?? this.maintenanceError,
      ...{ max_spool_rows: this.maxSpoolRows, max_spool_bytes: this.maxSpoolBytes, max_spool_age_ms: this.maxSpoolAgeMs, final_spool_rows: this.finalSpoolRows, node_rss_bytes: process.memoryUsage().rss, node_memory: process.memoryUsage() }
    };
  }
}

// No early-close grace: the transport owns the acquisition deadline; draining happens afterwards.
export function enforceWorkerCoverage(completion: WorkerEvent | undefined, durationMs: number, symbols: readonly string[], captureDeadline?: number): void {
  if (!completion || completion.expected_stop !== true || completion.stopReason !== "max_runtime_reached"
    || !Number.isFinite(completion.elapsed_ms) || (captureDeadline === undefined ? Number(completion.elapsed_ms) < durationMs
      : completion.capture_deadline_ms !== captureDeadline || Date.parse(String(completion.completed_at)) < captureDeadline
        || Date.parse(String(completion.started_at)) >= captureDeadline
        || Number(completion.elapsed_ms) !== Date.parse(String(completion.completed_at)) - Date.parse(String(completion.started_at)))
    || completion.requested_duration_ms !== durationMs) throw new Error("L2_WORKER_EARLY_EXIT");
  const lanes = (completion.l2 as { venues?: Array<Record<string, unknown>> } | undefined)?.venues ?? [];
  for (const symbol of symbols) {
    const lane = lanes.find((item) => item.symbol === symbol);
    if (!lane || !(completion.source_live_at_stop as string[] | undefined)?.includes(symbol)
      || !lane.firstLiveAt || !Number.isFinite(lane.longestSourceGapMs) || Number(lane.longestSourceGapMs) >= 60_000
      || !Number.isFinite(lane.lastBookFrameAt) || Date.parse(String(completion.completed_at)) - Number(lane.lastBookFrameAt) >= 20_000
      || !Number.isFinite(lane.totalLiveMs) || !Number.isFinite(lane.totalNonLiveMs)
      || Number(lane.totalLiveMs) + Number(lane.totalNonLiveMs) < (captureDeadline === undefined ? durationMs : captureDeadline - Date.parse(String(completion.started_at))) - 1000)
      throw new Error(`L2_SOURCE_COVERAGE_INCOMPLETE:${symbol}`);
  }
}

export function frameFromWorker(fact: WorkerFact, streamOrdinal: string): ExactL2FrameRecord {
  const integrity = fact.integrity;
  return makeFrame({
    venue: fact.venue, market_type: "perpetual", symbol: fact.symbol, venue_symbol: fact.venueSymbol,
    source: fact.source, event_type: fact.eventType, cycle_id: fact.cycleId, stream_ordinal: streamOrdinal,
    local_frame_ordinal: fact.localFrameOrdinal ?? streamOrdinal, exchange_event_time_native: fact.exchangeEventTime,
    exchange_event_time_unit: "ms", received_time: Number(fact.receivedTime), available_time: Number(fact.availableTime),
    first_update_id: integrity.firstUpdateId ?? null, final_update_id: integrity.finalUpdateId ?? null,
    previous_final_update_id: integrity.previousFinalUpdateId ?? null, last_update_id: integrity.lastUpdateId ?? null,
    seq_id: integrity.seqId ?? null, prev_seq_id: integrity.prevSeqId ?? null, deprecated_checksum: integrity.deprecatedChecksum ?? null,
    update_id: integrity.updateId ?? null, cross_sequence: integrity.crossSequence ?? null,
    bid_prices: fact.bids.map((level) => level.priceText), bid_sizes: fact.bids.map((level) => level.sizeText),
    ask_prices: fact.asks.map((level) => level.priceText), ask_sizes: fact.asks.map((level) => level.sizeText)
  });
}

function controlInput(lane: Lane, cycleId: string, streamOrdinal: string, eventType: L2ControlEventType, observedTime: number, reasonCode: string | null, related: string | null) {
  return { venue: lane.venue, market_type: "perpetual" as const, symbol: lane.symbol, venue_symbol: lane.venueSymbol, cycle_id: cycleId, stream_ordinal: streamOrdinal, event_type: eventType, observed_time: observedTime, reason_code: reasonCode, related_source_frame_id: related, applied_through_source_frame_id: related };
}

function nativeWatermark(integrity: Record<string, string>): string {
  return integrity.finalUpdateId ?? integrity.lastUpdateId ?? integrity.seqId ?? integrity.updateId ?? integrity.crossSequence ?? "0";
}

function laneKey(venue: L2Venue, symbol: L2Symbol): string { return `${venue}-${symbol}`; }

class BoundedMetric {
  private readonly values: number[] = [];
  private count = 0;
  private maximum = 0;
  observe(value: number): void {
    if (!Number.isFinite(value) || value < 0) return;
    this.count += 1; this.maximum = Math.max(this.maximum, value);
    if (this.values.length < 8_192) this.values.push(value);
    else { const index = (Math.imul(this.count, 2_654_435_761) >>> 0) % this.count; if (index < this.values.length) this.values[index] = value; }
  }
  summary() {
    if (!this.values.length) return { samples: 0, retained_samples: 0, p50: 0, p95: 0, p99: 0, p99_9: 0, max: 0 };
    const sorted = [...this.values].sort((left, right) => left - right);
  const at = (ratio: number) => sorted[Math.min(sorted.length - 1, Math.ceil(sorted.length * ratio) - 1)]!;
    return { samples: this.count, retained_samples: sorted.length, p50: at(.5), p95: at(.95), p99: at(.99), p99_9: at(.999), max: this.maximum };
  }
}

interface TailEvent {
  venue: L2Venue; symbol: L2Symbol; cycleId: string; localFrameOrdinal: string; received_time: number; available_time: number;
  trusted_view_latency_ms: number | null; exact_available_latency_ms: number; raw_payload_bytes: number;
  changed_bid_levels: number; changed_ask_levels: number; normalization_us: number; apply_us: number; trusted_topn_us: number;
  event_loop_delay_max_ms: number | null; event_loop_utilization: { idle: number; active: number; utilization: number } | null; gc_pause_ms: number | null; gc_kind: number | null;
  worker_cpu: { user: number; system: number } | null; compactor_active: boolean;
}

function recordTopK(events: TailEvent[], event: TailEvent): void {
  events.push(event);
  events.sort((left, right) => (right.trusted_view_latency_ms ?? right.exact_available_latency_ms) - (left.trusted_view_latency_ms ?? left.exact_available_latency_ms));
  if (events.length > 64) events.length = 64;
}

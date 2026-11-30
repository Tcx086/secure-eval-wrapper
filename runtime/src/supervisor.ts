import { continuousDeadline } from "./continuous-deadline.js";
import { workstationWorkerArgs } from "./production-paths.js";
import { admitWriterPaths } from "./path-admission.js";
import { randomUUID } from "node:crypto";
import { once } from "node:events";
import { statfs } from "node:fs/promises";
import path from "node:path";
import readline from "node:readline";
import type { RuntimeConfig } from "./config.js";
import { canonicalJson } from "./identity.js";
import { LandingCoordinator, type LandingOutput, type RawCapturedFile } from "./landing.js";
import { ProcessOwner } from "./process-owner.js";
import { BoundedEventQueue } from "./queue.js";
import { ReconnectBudget } from "./reconnect.js";
import { RecoveryManager } from "./recovery.js";
import { SpoolStore, type SpoolBatch } from "./spool.js";
import { VENUES, type FactualRecord, type NormalizedPublicTrade, type PublicMarketType, type SourceFact, type Venue } from "./types.js";
import { WatermarkManager } from "./watermarks.js";
import { NormalizationEvidence, validCount } from "./normalization-evidence.js";
import { DiagnosticJournal, DiagnosticLines, safeDiagnostic, networkObservation } from "./diagnostics.js";
import { SourceTelemetry } from "./source-telemetry.js";

export interface VenueWorkerResult {
  venue: Venue;
  market_type: PublicMarketType | "option" | "state";
  attempts: number;
  exit_codes: Array<number | null>;
  events: number;
  connected: boolean;
  source_identity_blocked: number;
  normalization_rejections: number;
  normalization_evidence?: ReturnType<NormalizationEvidence["summary"]>;
  coverage?: { requested_start: number; requested_deadline: number; result: "PASS" | "FAIL"; attempts: Array<{ start: number; deadline: number; terminal_at: number; terminal_reason: string; result: "PASS" | "FAIL" }> };
  subscription_acknowledgements: number;
  subscription_channels_sent: string[];
  subscription_channels_acknowledged: string[];
  subscription_errors: number;
  transport_interruptions: number;
  connection_errors: number;
  stop_reasons: string[];
  terminal_state: "COMPLETED" | "DEGRADED" | "TERMINAL_DEGRADED";
  session_reports: unknown[];
  latest_poll_error?: string | null;
  terminal_failure?: Record<string, unknown>;
}

export interface WorkerStatus {
  type: "status";
  source: "deribit" | "hyperliquid";
  poll: "full_state" | "market_state";
  snapshot_id: string;
  completed_at: string;
  row_count: number;
}

export interface SupervisorResult {
  runtime_instance_id: string;
  started_at: string;
  finished_at: string;
  duration_ms: number;
  workers: VenueWorkerResult[];
  events: number;
  bytes: number;
  spool_batches: Array<{ batch: SpoolBatch; records: FactualRecord[]; landing: LandingOutput }>;
  landed_files: RawCapturedFile[];
  watermarks: ReturnType<WatermarkManager["all"]>;
  disk_free_bytes: number;
  max_queue_depth: number;
  max_landing_latency_ms: number;
  temporal_diagnostics?: Supervisor["temporalDiagnostics"];
  state: "HEALTHY" | "DEGRADED" | "DISK_PRESSURE" | "LANDING_BACKPRESSURE";
}

export interface SupervisorRunOptions {
  capture_deadline_ms?: number;
  barrier_schema?: string;
  acknowledge_after_landing?: boolean;
  retain_records?: boolean;
  retain_batch_history?: boolean;
  on_event?: (event: FactualRecord, bytes: number) => void;
  on_batch_landed?: (value: { batch: SpoolBatch; landing: LandingOutput; records: FactualRecord[]; landing_latency_ms: number }) => void | Promise<void>;
  on_worker_status?: (status: WorkerStatus) => void;
  on_barrier?: (receipt: Record<string, unknown>) => Promise<void>;
  on_diagnostic?: (event: Record<string, unknown>) => void;
  on_worker_terminal_failure?: (worker: VenueWorkerResult) => void | Promise<void>;
  on_fatal?: (error: Error) => Promise<void>;
}

const healthyWorker = (worker: VenueWorkerResult) => worker.connected && worker.events > 0 && worker.coverage?.result === "PASS";

export class Supervisor {
  readonly runtimeInstanceId: string;
  readonly owner: ProcessOwner;
  readonly queue: BoundedEventQueue;
  readonly spool: SpoolStore;
  readonly watermarks: WatermarkManager;
  private stopping = false;
  private streams = new Set<NodeJS.ReadableStream>();
  private latestWorkers: VenueWorkerResult[] = [];
  private observedLanes = new Set<string>();
  private peakQueueDepth = 0;
  private peakLandingLatencyMs = 0;
  private maxHeartbeatDelayMs = 0;
  readonly pending = new Map<string, SpoolBatch>();
  private hourlyBarriers = false;
  private barrierSchema = "v2-producer-barrier-v1";
  private sourceTelemetry?: SourceTelemetry;

  constructor(readonly config: RuntimeConfig, readonly landing: LandingCoordinator, owner?: ProcessOwner, runtimeInstanceId?: string) {
    this.runtimeInstanceId = runtimeInstanceId ?? `runtime-instance:${randomUUID()}`;
    this.owner = owner ?? new ProcessOwner(this.runtimeInstanceId);
    this.queue = new BoundedEventQueue(config.queue.max_events, config.queue.max_bytes, config.queue.pause_ratio, config.queue.resume_ratio);
    this.spool = new SpoolStore(path.join(config.paths.state_root, "raw-spool-v1"), config.spool.max_batches, config.spool.max_bytes);
    this.watermarks = new WatermarkManager(path.join(config.paths.state_root, "watermarks.json"));
  }

  async runBounded(jobId: string, durationMs: number, maximumDurationMs = 600_000, options: SupervisorRunOptions = {}): Promise<SupervisorResult> {
    if (process.platform === "linux" || process.env.MICROSTRUCTURE_MANAGED_LINUX || process.env.COLLECTOR_CONFIG)
      admitWriterPaths(this.config.paths.python_path, this.config.paths.database_root, this.config.paths.state_root);
    this.hourlyBarriers = Boolean(options.on_barrier);
    this.barrierSchema = options.barrier_schema ?? "v2-producer-barrier-v1";
    if (!Number.isSafeInteger(durationMs) || durationMs <= 0 || durationMs > maximumDurationMs) throw new Error("runtime duration exceeds the authorized bound");
    const startedMs = Date.now(); const startedAt = new Date(startedMs).toISOString();
    this.observedLanes.clear();
    const disk = await statfs(this.config.paths.database_root);
    const diskFree = disk.bavail * disk.bsize;
    if (diskFree < this.config.disk.minimum_free_bytes) return this.emptyResult(startedAt, startedMs, diskFree, "DISK_PRESSURE");
    await this.spool.initialize(); await this.watermarks.restore();
    for (const lane of this.config.required_lanes) this.watermarks.registerLane(lane, "trades");
    const recovery = await new RecoveryManager(this.spool).recover({ landing: this.landing, jobId: `${jobId}-recovery`, watermarks: this.watermarks,
      onPending: (batch) => this.pending.set(batch.batch_id, batch), onAcknowledged: (batch) => this.pending.delete(batch.batch_id) });
    if (recovery.state !== "RECOVERY_COMPLETE") throw new Error("unrecovered finalized spool batch");
    this.sourceTelemetry = new SourceTelemetry(jobId, [
      ...this.config.required_lanes.map(l => { const [venue, , symbol] = l.split('|'); return {venue: venue!, symbol: symbol!, stream: 'TRADE'}; }),
      ...this.config.specialized_workers.flatMap(worker => ['BTC', 'ETH'].flatMap(symbol => (worker === 'deribit|option'
        ? ['OPTION_TRADE', 'OPTION_INSTRUMENT', 'OPTION_STATE'].map(stream => ({venue: 'deribit', symbol, stream,
          ...(stream === 'OPTION_TRADE' ? {} : { expected_poll_interval_ms: this.config.specialized!.deribit_option_state_interval_ms })}))
        : [{venue: 'hyperliquid', symbol, stream: 'MARKET_STATE', expected_poll_interval_ms: this.config.specialized!.hyperliquid_state_interval_ms}])))
    ], Date.now, this.runtimeInstanceId);
    const telemetry = this.sourceTelemetry;
    const publishTelemetry = (state = 'RUNNING') => telemetry.publish(path.join(this.config.paths.state_root, 'source-telemetry.json'), state, {
      queue_rows: this.queue.depth, queue_bytes: this.queue.bytes,
      spool_rows: [...this.pending.values()].reduce((n,b)=>n+b.rows,0), spool_bytes: [...this.pending.values()].reduce((n,b)=>n+b.bytes,0)
    });
    const batches: SupervisorResult["spool_batches"] = [];
    const files: RawCapturedFile[] = [];
    let totalEvents = 0; let totalBytes = 0; let pipelineFailure: Error | null = null; let draining = false; let queuedSinceMs: number | null = null;
    let fatalEvidence = Promise.resolve();
    const failPipeline = (error: unknown) => {
      if (pipelineFailure) return;
      pipelineFailure = error instanceof Error ? error : new Error(String(error));
      fatalEvidence = options.on_fatal?.(pipelineFailure).catch(() => {}) ?? Promise.resolve();
      this.stopping = true;
      this.owner.stopAllOwned();
    };

    let landedEvents = 0;
    let barriers = Promise.resolve();
    const drain = async (force = false) => {
      if (draining || pipelineFailure || this.queue.depth === 0) return;
      if (!shouldFinalizePartition(force, this.queue.depth, this.queue.bytes, queuedSinceMs === null ? 0 : Date.now() - queuedSinceMs, this.config.partition)) return;
      draining = true;
      try {
        const records = await this.queue.drainCooperatively(this.config.partition.max_rows, this.config.partition.max_bytes);
        if (!records.length) return;
        if (!this.queue.isBackpressured) for (const stream of this.streams) stream.resume?.();
        queuedSinceMs = this.queue.depth > 0 ? Date.now() : null;
        const batch = await this.spool.finalize(records, this.runtimeInstanceId, this.config.metadata.workstation_identity, this.config.metadata.runtime_identity);
        this.pending.set(batch.batch_id, batch);
        await this.spool.verify(batch);
        const landingStarted = Date.now();
        const output = await this.landing.land(batch, jobId);
        telemetry.landed(records);
        const landingLatencyMs = Date.now() - landingStarted;
        this.peakLandingLatencyMs = Math.max(this.peakLandingLatencyMs, landingLatencyMs);
        this.watermarks.applyRawLanding(output.watermarks_by_lane, new Date().toISOString());
        if (options.retain_batch_history !== false) files.push(...output.files);
        await options.on_batch_landed?.({ batch, records, landing: output, landing_latency_ms: landingLatencyMs });
        if (options.acknowledge_after_landing) {
          await this.spool.acknowledge(batch);
          this.pending.delete(batch.batch_id);
        }
        landedEvents += records.length;
        if (options.retain_batch_history !== false) batches.push({ batch, records: options.retain_records === false ? [] : records, landing: output });
        if (!this.queue.isBackpressured) for (const stream of this.streams) stream.resume?.();
      } catch (error) {
        telemetry.write_failure = {at: new Date().toISOString(), message: String(safeDiagnostic(String(error))).slice(0,500)};
        failPipeline(error);
      }
      finally { draining = false; }
    };
    const endAt = options.capture_deadline_ms ?? startedMs + durationMs;
    if (options.capture_deadline_ms !== undefined && (!Number.isSafeInteger(endAt) || endAt <= Date.now() || endAt > startedMs + durationMs))
      throw new Error("INVALID_CANARY_CAPTURE_WINDOW");
    let lastHeartbeat = performance.now();
    let lastTelemetry = -Infinity;
    const interval = setInterval(() => {
      const now = performance.now();
      this.maxHeartbeatDelayMs = Math.max(this.maxHeartbeatDelayMs, now - lastHeartbeat - 100);
      lastHeartbeat = now;
      if (now - lastTelemetry >= 5000) { lastTelemetry = now; void publishTelemetry(); }
      void drain(false);
    }, 100);
    this.latestWorkers = requiredWorkerResults(this.config.required_lanes, this.config.specialized_workers);
    const notified = new Set<VenueWorkerResult>();
    const unavailable = async (worker: VenueWorkerResult) => {
      if (pipelineFailure || notified.has(worker)) return;
      notified.add(worker);
      const target = totalEvents;
      await barriers;
      while (landedEvents < target && !pipelineFailure) {
        if (draining) await delay(10); else await drain(true);
      }
      if (!pipelineFailure) await options.on_worker_terminal_failure?.(worker);
    };
    const workerPromises = this.latestWorkers.map((workerResult) => this.runWorker(workerResult, jobId, endAt, (event, callbackEnteredAt) => {
      validateEvent(event, workerResult, this.config.required_lanes);
      telemetry.receive(event);
      this.observedLanes.add(factualLane(event));
      const bytes = Buffer.byteLength(canonicalJson(event)); totalEvents += 1; totalBytes += bytes;
      options.on_event?.(event, bytes);
      if (isTrade(event)) this.watermarks.observe(event);
      if (this.queue.depth === 0) queuedSinceMs = Date.now();
      const state = this.queue.enqueue(event, callbackEnteredAt);
      this.peakQueueDepth = Math.max(this.peakQueueDepth, this.queue.depth);
      if (state === "LANDING_BACKPRESSURE") for (const stream of this.streams) stream.pause?.();
    }, (status) => options.on_worker_status?.(status), options.on_diagnostic, startedMs, receipt => {
      const target = totalEvents;
      barriers = barriers.then(async () => {
        // Windows process clocks can differ by a millisecond. Never publish a
        // durable frontier before this process has actually reached it.
        const ahead = Number(receipt.through_ms) - Date.now();
        if (ahead > 0) await delay(ahead + 1);
        if (Number(receipt.through_ms) > Date.now()) throw new Error("producer barrier clock did not converge");
        while (landedEvents < target && !pipelineFailure) {
          if (draining) await delay(10); else await drain(true);
        }
        if (pipelineFailure) throw pipelineFailure;
        await options.on_barrier?.({ ...receipt, durable_barrier: "PASS", landed_prefix: target });
      }).catch(failPipeline);
    }, unavailable).then(async worker => {
      if (!healthyWorker(worker)) await unavailable(worker);
      return worker;
    }));
    let workers: VenueWorkerResult[];
    try { workers = await Promise.all(workerPromises); }
    catch (error) { failPipeline(error); await fatalEvidence; throw error; }
    finally {
      clearInterval(interval);
      await publishTelemetry(pipelineFailure ? 'FAILED' : 'DRAINING');
      // A prior in-flight snapshot may have coalesced the first publication.
      await publishTelemetry(pipelineFailure ? 'FAILED' : 'DRAINING');
    }
    if (draining) while (draining) await delay(10);
    while (this.queue.depth > 0 && !pipelineFailure) {
      await drain(true);
      if (draining) while (draining) await delay(10);
    }
    if (pipelineFailure) { await publishTelemetry('FAILED'); await fatalEvidence; throw pipelineFailure; }
    await barriers;
    if (pipelineFailure) { await publishTelemetry('FAILED'); await fatalEvidence; throw pipelineFailure; }
    await this.watermarks.persist();
    await publishTelemetry('STOPPED');
    const finishedAt = new Date().toISOString();
    return {
      runtime_instance_id: this.runtimeInstanceId,
      started_at: startedAt,
      finished_at: finishedAt,
      duration_ms: Date.now() - startedMs,
      workers,
      events: totalEvents,
      bytes: totalBytes,
      spool_batches: batches,
      landed_files: files,
      watermarks: this.watermarks.all(),
      disk_free_bytes: diskFree,
      max_queue_depth: this.peakQueueDepth,
      max_landing_latency_ms: this.peakLandingLatencyMs,
      temporal_diagnostics: this.temporalDiagnostics,
      state: workers.every(healthyWorker) ? "HEALTHY" : "DEGRADED"
    };
  }

  private readonly capturePids = new Set<number>();

  deadlineStop(): void {
    // Dedicated, independently scheduled deadline notification. Writers remain owned and alive.
    this.stopping = true;
    for (const pid of this.capturePids) if (this.owner.isOwned(pid)) this.owner.stopExact(pid, "SIGUSR2");
    for (const stream of this.streams) stream.resume();
  }

  gracefulStop(): void {
    this.stopping = true;
    // Persistence/certification can share this owner; let durable work drain.
    for (const pid of this.capturePids) if (this.owner.isOwned(pid)) this.owner.stopExact(pid);
    for (const stream of this.streams) stream.resume();
  }

  workerResults(): VenueWorkerResult[] {
    return this.latestWorkers.map((worker) => ({
      ...worker,
      exit_codes: [...worker.exit_codes],
      subscription_channels_sent: [...worker.subscription_channels_sent],
      subscription_channels_acknowledged: [...worker.subscription_channels_acknowledged],
      stop_reasons: [...worker.stop_reasons],
      session_reports: [...worker.session_reports]
    }));
  }

  get maxQueueDepth(): number { return this.peakQueueDepth; }
  get maxLandingLatencyMs(): number { return this.peakLandingLatencyMs; }
  get temporalDiagnostics() { return { ...this.queue.timing, max_heartbeat_delay_ms: this.maxHeartbeatDelayMs }; }

  private async runWorker(result: VenueWorkerResult, jobId: string, endAt: number, onEvent: (event: FactualRecord, callbackEnteredAt: number) => void, onStatus: (status: WorkerStatus) => void, onDiagnostic?: (event: Record<string, unknown>) => void, requestedStart = Date.now(), onBarrier?: (receipt: Record<string, unknown>) => void, onUnavailable?: (worker: VenueWorkerResult) => Promise<void>): Promise<VenueWorkerResult> {
    const venue = result.venue;
    const marketType = result.market_type;
    const budget = new ReconnectBudget(this.config.reconnect);
    const evidence = new NormalizationEvidence();
    const coverage: NonNullable<VenueWorkerResult["coverage"]> = result.coverage = { requested_start: requestedStart, requested_deadline: endAt, result: "FAIL", attempts: [] };
    let lastDirectReason: string | null = null;
    let lastStderrTail = "";
    let previousConnections: string[] = [];
    const renewable = continuousDeadline();
    while (!this.stopping && Date.now() < (renewable?.() ?? endAt)) {
      result.attempts += 1;
      const attemptStart = Date.now();
      const source = String(result.attempts);
      evidence.start(source);
      evidence.start(`${source}:export`);
      const syncEvidence = () => { result.normalization_evidence = evidence.summary(); result.normalization_rejections = result.normalization_evidence.count; };
      syncEvidence();
      endAt = renewable?.() ?? endAt;
      const remaining = Math.min(86_400_000, Math.max(1, endAt - Date.now()));
      const worker = this.spawnWorkstationWorker(venue, marketType, jobId, remaining, result.attempts);
      this.capturePids.add(worker.owned_pid);
      worker.child.once("close", () => this.capturePids.delete(worker.owned_pid));
      const stdout = worker.child.stdout;
      if (!stdout) throw new Error("venue worker stdout is unavailable");
      this.streams.add(stdout);
      const lines = readline.createInterface({ input: stdout });
      let transportFailure: Error | null = null;
      let recovered = false;
      lines.on("line", (line) => {
        const callbackEnteredAt = performance.now();
        if (!line.trim()) return;
        try {
          const message = JSON.parse(line) as { type: string; event?: FactualRecord } & Partial<Omit<WorkerStatus, "type">>;
          if (message.type === "hourly_barrier") {
            const receipt = message as Record<string, unknown>;
            const producer = marketType === "option" || marketType === "state" ? venue : `${venue}:TRADE_TAPE`;
            if (!this.hourlyBarriers || receipt.schema_version !== this.barrierSchema || receipt.producer !== producer || !Number.isSafeInteger(receipt.through_ms)
              || !Number.isSafeInteger(receipt.published_ms) || Number(receipt.through_ms) > Number(receipt.published_ms)
              || Number(receipt.published_ms) > Date.now() + 100 || !["PASS", "FAIL"].includes(String(receipt.result))) throw new Error("invalid producer barrier");
            onBarrier?.({ ...receipt, result: this.barrierSchema === "v2-producer-barrier-v1" && (result.attempts > 1 || result.transport_interruptions || result.normalization_rejections) ? "FAIL" : receipt.result }); return;
          }
          if (message.type === "status") { const status = message as WorkerStatus; validateWorkerStatus(status, result);
            this.sourceTelemetry?.pollComplete(venue, status.snapshot_id, status.completed_at, status.row_count);
            result.connected = true; onStatus(status); return; }
          if (message.type !== "event" || !message.event) throw new Error("venue worker emitted an invalid transport message");
          onEvent(message.event, callbackEnteredAt);
          if (!recovered) { budget.reset(); recovered = true; }
          result.events += 1;
        } catch (error) {
          transportFailure = error instanceof Error ? error : new Error(String(error));
          if (this.owner.isOwned(worker.owned_pid)) this.owner.stopExact(worker.owned_pid);
        }
      });
      let stderr = "";
      let terminalLine: string | undefined;
      const journal = new DiagnosticJournal(path.join(this.config.paths.state_root, "producer-diagnostics", `${venue}-${marketType}.jsonl`));
      const connections = new Set<string>();
      const diagnostic = (event: Record<string, unknown>, relay = true) => {
        const connection = event.connection_id ?? event.cycle_id;
        if (typeof connection === "string") {
          if (connections.size >= 16 && !connections.has(connection)) connections.delete(connections.values().next().value!);
          connections.add(connection);
        }
        this.sourceTelemetry?.diagnostic(venue, { attempt: result.attempts, ...event });
        journal.append({ run_id: jobId, runtime_instance_id: this.runtimeInstanceId, source: venue,
          capability: marketType === "option" ? "OPTION_FEED" : marketType === "state" ? "MARKET_STATE" : "TRADE_TAPE",
          session_id: `${this.runtimeInstanceId}:${venue}:${marketType}`, process_id: worker.owned_pid, attempt: result.attempts, ...event });
        const safe = safeDiagnostic(event) as Record<string, unknown>;
        if (String(event.event_type).startsWith("WS_")) console.error(`WS_SESSION_DIAG ${JSON.stringify(safe)}`);
        if (event.type === "WORKER_TERMINAL_FAILURE") console.error(JSON.stringify(safe));
        if (relay) onDiagnostic?.(safe);
      };
      diagnostic({ event_type: "PRODUCER_STARTED", previous_connection_ids: previousConnections, network_observation: networkObservation() });
      const stderrLines = new DiagnosticLines((line, discarded) => {
        if (discarded) {
          diagnostic({ event_type: "STDERR_TRUNCATED", classification: line.match(/"(?:event_type|classification)"\s*:\s*"([^"]+)"/)?.[1] ?? line.split(" ")[0], discarded_chars: discarded, prefix: line.slice(0, 2048) });
          return;
        }
        observeSpecializedError(line, result);
        if (line.startsWith("{")) {
          try { if (JSON.parse(line).type === "session_report") terminalLine = line; } catch { /* Not a report. */ }
        }
        const prefix = ["WS_SESSION_DIAG ", "SPECIALIZED_SOURCE_ERROR ", "SOURCE_DIAG "].find(prefix => line.startsWith(prefix));
        if (!prefix) return;
        const event = JSON.parse(line.slice(prefix.length));
        if (event.event_type === "NORMALIZATION_REJECTED") { evidence.observe(event.normalization_stage === "export" ? `${source}:export` : source, event.normalization_count); syncEvidence(); }
        diagnostic(event);
      });
      worker.child.stderr?.setEncoding("utf8");
      worker.child.stderr?.on("data", (chunk: string) => {
        stderr = (stderr + chunk).slice(-1024 * 1024);
        try { stderrLines.push(chunk); }
        catch (error) { transportFailure = error instanceof Error ? error : new Error(String(error)); if (this.owner.isOwned(worker.owned_pid)) this.owner.stopExact(worker.owned_pid); }
      });
      const [code, signal] = await once(worker.child, "close") as [number | null, NodeJS.Signals | null];
      lines.close(); this.streams.delete(stdout); result.exit_codes.push(code);
      stderrLines.flush();
      diagnostic({ event_type: "PRODUCER_EXIT", exit_code: code, signal, connection_ids: [...connections],
        disconnect_origin: this.stopping ? "LOCAL" : code !== 0 || signal ? "WORKER_FAILURE" : "UNKNOWN",
        network_observation: networkObservation(), transport_failure: transportFailure ? String(transportFailure) : null });
      previousConnections = [...connections];
      let stopReason: string | null = null;
      let terminalSession: Record<string, unknown> | undefined;
      let backpressure = false;
      let outputFailure: string | null = null;
      let outputPressure: unknown = null;
      let cycleId: string | null = null;
      let sessionReason: string | null = null;
      let lastFacts: unknown[] = [];
      for (const line of [...stderr.split(/\r?\n/).filter(line => line.startsWith("WS_SESSION_DIAG ")), ...(terminalLine ? [terminalLine] : [])]) {
        if (line.startsWith("WS_SESSION_DIAG ")) {
          try {
            const diagnostic = JSON.parse(line.slice("WS_SESSION_DIAG ".length)) as Record<string, unknown>;
            if (typeof diagnostic.cycle_id === "string") cycleId = diagnostic.cycle_id;
            if (typeof diagnostic.direct_reason === "string") sessionReason = diagnostic.direct_reason;
            if (typeof diagnostic.close_reason === "string") sessionReason = diagnostic.close_reason;
            if (Array.isArray(diagnostic.last_facts)) lastFacts = diagnostic.last_facts.slice(-64);
          } catch { /* malformed child diagnostics remain non-authoritative */ }
          continue;
        }
        try {
          const parsed = JSON.parse(line) as Record<string, unknown>;
          if (parsed.type === "session_report") {
            result.session_reports.push(parsed);
            const report = parsed.report as Record<string, unknown>;
            const session = report?.session as Record<string, unknown>;
            terminalSession = session;
            backpressure ||= parsed.stdout_backpressure === true;
            outputFailure = typeof parsed.output_failure === "string" ? parsed.output_failure : null;
            outputPressure = parsed.output_pressure ?? null;
            stopReason = typeof session?.stopReason === "string" ? session.stopReason : stopReason;
            const venues = session?.venues as Array<Record<string, unknown>>;
            const venueReport = venues?.[0];
            if (venueReport?.connected === true) result.connected = true;
            result.source_identity_blocked += reportCount(report?.blocked_missing_source_identity);
            const exportErrors = report?.rejected_invalid_event;
            const nativeErrors = venueReport?.normalizationErrors;
            evidence.finish(source, nativeErrors);
            evidence.finish(`${source}:export`, exportErrors);
            syncEvidence();
            result.subscription_acknowledgements += reportCount(venueReport?.subscribeAcks);
            result.subscription_channels_sent = uniqueStrings(result.subscription_channels_sent, venueReport?.subscriptionChannelsSent);
            result.subscription_channels_acknowledged = uniqueStrings(result.subscription_channels_acknowledged, venueReport?.subscriptionChannelsAcknowledged);
            result.subscription_errors += reportCount(venueReport?.subscriptionErrors);
            result.transport_interruptions += reportCount(venueReport?.transportInterruptions);
            result.connection_errors += Array.isArray(venueReport?.connectionErrors) ? venueReport.connectionErrors.length : 0;
            if (stopReason !== null) result.stop_reasons.push(stopReason);
          }
        } catch { /* bounded stderr diagnostics remain non-authoritative */ }
      }
      const stderrTail = stderr.trim().slice(-4096);
      if (sessionReason !== null || stopReason !== null) lastDirectReason = sessionReason ?? stopReason;
      else if (stderrTail) lastDirectReason = stderrTail;
      if (stderrTail) lastStderrTail = stderrTail;
      diagnostic({
        event_type: "WS_WORKER_EXIT",
        timestamp_utc: new Date().toISOString(),
        venue,
        market: marketType,
        worker: `${venue}-${marketType}`,
        cycle_id: cycleId,
        connection_id: [...connections].at(-1) ?? null,
        connection_ids: [...connections],
        attempt: result.attempts,
        exit_code: code,
        signal: signal ?? null,
        direct_reason: sessionReason ?? stopReason ?? `worker exited with code ${code ?? "null"}`,
        stderr_tail: stderrTail,
        last_facts: lastFacts
      });
      endAt = renewable?.() ?? endAt;
      coverage.requested_deadline=endAt;
      const terminalAt = Date.now();
      const finished = Date.parse(String(terminalSession?.finishedAt));
      const sessionStart = Date.parse(String(terminalSession?.startedAt));
      const deadlineReached = !transportFailure && code === 0 && !signal && !backpressure && stopReason === "max_runtime_reached"
        && terminalAt >= endAt && finished >= endAt && finished <= terminalAt && sessionStart >= attemptStart && sessionStart < endAt
        && validCount(terminalSession?.durationMs) && terminalSession.durationMs === finished - sessionStart;
      const reason = backpressure || code === 3 ? "BACKPRESSURE_ABORT" : stopReason === "user_interrupt" ? "OPERATOR_ABORT"
        : deadlineReached ? "DEADLINE_REACHED" : this.stopping ? "OPERATOR_ABORT" : transportFailure ? "TRANSPORT_FAILED" : "WORKER_FAILED";
      coverage.attempts.push({ start: attemptStart, deadline: endAt, terminal_at: terminalAt, terminal_reason: reason, result: deadlineReached ? "PASS" : "FAIL" });
      const continuous = coverage.attempts.every((attempt, i, chain) => i === 0 || attempt.start <= chain[i - 1]!.terminal_at);
      coverage.result = deadlineReached && continuous && !coverage.attempts.some(a => ["OPERATOR_ABORT", "BACKPRESSURE_ABORT"].includes(a.terminal_reason)) ? "PASS" : "FAIL";
      diagnostic({ event_type: "PRODUCER_COVERAGE", requested_deadline: endAt, terminal_at: terminalAt,
        reason, coverage_result: coverage.result, output_failure: outputFailure, output_pressure: outputPressure });
      if (!deadlineReached) {
        result.terminal_failure = { type: "WORKER_COVERAGE_LOST", event_type: "WORKER_COVERAGE_LOST",
          worker: `${venue}-${marketType}`, process_id: worker.owned_pid, exit_code: code, signal: signal ?? null,
          requested_deadline: endAt, terminal_at: terminalAt, reason, output_failure: outputFailure,
          stop_reason: stopReason, premature: terminalAt < endAt, observed_events: result.events,
          last_facts: lastFacts, result: "FAIL" };
        diagnostic(result.terminal_failure);
      }
      if (transportFailure) throw transportFailure;
      if (terminalAt >= endAt || this.stopping) {
        result.terminal_state = result.connected && coverage.result === "PASS" ? "COMPLETED" : "DEGRADED";
        if (result.terminal_state !== "COMPLETED") diagnostic({ ...result.terminal_failure, type: "WORKER_TERMINAL_FAILURE", event_type: "WORKER_TERMINAL_FAILURE" }, false);
        break;
      }
      this.watermarks.transportSessionInterrupted(venue, marketType);
      result.transport_interruptions += 1;
      const reconnect = budget.next();
      if (reconnect.state === "TERMINAL_DEGRADED") {
        diagnostic({
          type: "WORKER_TERMINAL_FAILURE",
          worker: `${venue}-${marketType}`,
          timestamp: new Date().toISOString(),
          exit_code: code,
          signal: signal ?? null,
          reason: lastDirectReason ?? `worker exited with code ${code ?? "null"}`,
          stderr_tail: lastStderrTail
        }, false); // runBounded publishes the single terminal failure callback.
        result.terminal_state = "TERMINAL_DEGRADED";
        await onUnavailable?.(result);
      }
      const backoffMs = Math.min(reconnect.delay_ms, Math.max(0, endAt - Date.now()));
      diagnostic({
        event_type: "WS_RECONNECT_SCHEDULED",
        timestamp_utc: new Date().toISOString(),
        venue,
        market: marketType,
        worker: `${venue}-${marketType}`,
        cycle_id: cycleId,
        previous_cycle_id: cycleId,
        previous_connection_ids: [...connections],
        previous_exit_reason: sessionReason ?? stopReason ?? `worker exited with code ${code ?? "null"}`,
        next_attempt: result.attempts + 1,
        backoff_ms: backoffMs
      });
      const retryAt = Date.now() + backoffMs;
      while (!this.stopping && Date.now() < retryAt) await delay(Math.min(250, retryAt - Date.now()));
    }
    return result;
  }

  private spawnWorkstationWorker(venue: Venue, marketType: VenueWorkerResult["market_type"], jobId: string, durationMs: number, attempt: number) {
    const specialized = marketType === "option" || marketType === "state";
    const launch = workstationWorkerArgs(this.config.paths.workstation_root, specialized ? "specialized-public-feed-cli" : "normalized-public-feed-cli");
    if (specialized) {
      const settings = this.config.specialized;
      if (!settings) throw new Error("specialized worker has no specialized configuration");
      const interval = venue === "deribit" ? settings.deribit_option_state_interval_ms : settings.hyperliquid_state_interval_ms;
      return this.owner.spawn(jobId, this.config.paths.node_path, [...launch, "--source", venue, "--max-runtime-ms", String(durationMs), "--interval-ms", String(interval), "--timeout-ms", String(settings.request_timeout_ms)], { cwd: this.config.paths.workstation_root, stdio: ["ignore", "pipe", "pipe"], env: { V2_HOURLY_BARRIERS: this.hourlyBarriers ? "1" : undefined, V2_PRODUCER_BARRIER_SCHEMA: this.barrierSchema } });
    }
    const publicMarketType = marketType as PublicMarketType;
    const symbols = this.config.required_lanes.filter((lane) => lane.startsWith(`${venue}|${marketType}|`)).map((lane) => lane.split("|")[2]!).sort();
    const args = [...launch, "--venue", venue, "--market-type", publicMarketType, "--symbols", symbols.join(","), "--max-runtime-ms", String(durationMs)];
    const env: NodeJS.ProcessEnv = { WS_WORKER_ATTEMPT: String(attempt), DERIBIT_SEQUENCE_BASELINES: undefined, V2_HOURLY_BARRIERS: this.hourlyBarriers ? "1" : undefined, V2_PRODUCER_BARRIER_SCHEMA: this.barrierSchema };
    if (venue === "deribit" && attempt > 1) {
      const baselines = Object.fromEntries(this.watermarks.all()
        .filter((lane) => this.observedLanes.has(lane.lane_id) && lane.lane_id.startsWith(`deribit|${marketType}|`) && lane.source_sequence_watermark !== null)
        .map((lane) => [lane.lane_id.split("|")[2]!, lane.source_sequence_watermark]));
      if (Object.keys(baselines).length > 0) env.DERIBIT_SEQUENCE_BASELINES = JSON.stringify(baselines);
    }
    return this.owner.spawn(jobId, this.config.paths.node_path, args, {
      cwd: this.config.paths.workstation_root,
      stdio: ["ignore", "pipe", "pipe"],
      env
    });
  }

  private emptyResult(startedAt: string, startedMs: number, diskFree: number, state: SupervisorResult["state"]): SupervisorResult {
    return { runtime_instance_id: this.runtimeInstanceId, started_at: startedAt, finished_at: new Date().toISOString(), duration_ms: Date.now() - startedMs, workers: [], events: 0, bytes: 0, spool_batches: [], landed_files: [], watermarks: [], disk_free_bytes: diskFree, max_queue_depth: 0, max_landing_latency_ms: 0, temporal_diagnostics: this.temporalDiagnostics, state };
  }
}

function emptyWorkerResult(venue: Venue, marketType: VenueWorkerResult["market_type"]): VenueWorkerResult {
  return {
    venue,
    market_type: marketType,
    attempts: 0,
    exit_codes: [],
    events: 0,
    connected: false,
    source_identity_blocked: 0,
    normalization_rejections: 0,
    subscription_acknowledgements: 0,
    subscription_channels_sent: [],
    subscription_channels_acknowledged: [],
    subscription_errors: 0,
    transport_interruptions: 0,
    connection_errors: 0,
    stop_reasons: [],
    terminal_state: "DEGRADED",
    session_reports: []
  };
}

export function requiredWorkerResults(lanes: string[], specializedWorkers: RuntimeConfig["specialized_workers"]): VenueWorkerResult[] {
  const workers = new Map<string, VenueWorkerResult>();
  for (const lane of lanes) {
    const [venue, marketType] = lane.split("|") as [Venue, PublicMarketType];
    workers.set(`${venue}|${marketType}`, workers.get(`${venue}|${marketType}`) ?? emptyWorkerResult(venue, marketType));
  }
  for (const worker of specializedWorkers) {
    const [venue, marketType] = worker.split("|") as [Venue, "option" | "state"];
    workers.set(worker, emptyWorkerResult(venue, marketType));
  }
  return [...workers.entries()].sort(([left], [right]) => left.localeCompare(right)).map(([, worker]) => worker);
}

function uniqueStrings(existing: string[], candidate: unknown): string[] {
  const values = Array.isArray(candidate) ? candidate.filter((value): value is string => typeof value === "string") : [];
  return [...new Set([...existing, ...values])].sort();
}

function reportCount(value: unknown): number {
  if (value === undefined) return 0;
  return isCount(value) ? value : 1;
}

function isCount(value: unknown): value is number {
  return Number.isSafeInteger(value) && (value as number) >= 0;
}

function validateEvent(event: FactualRecord, worker: Pick<VenueWorkerResult, "venue" | "market_type">, requiredLanes: string[]): void {
  if (!isTrade(event)) { validateSourceFact(event, worker); return; }
  const required = ["schema_version", "venue", "market_type", "symbol", "instrument_id", "source", "source_channel", "source_event_key", "exchange_event_time", "received_time", "available_time", "timing_provenance", "side", "price", "size"];
  const optional = new Set(["source_sequence", "source_ordinal"]);
  if (Object.keys(event).some((key) => !required.includes(key) && !optional.has(key)) || required.some((key) => !(key in event))) throw new Error("normalized transport event has unknown or missing fields");
  if (!VENUES.includes(event.venue) || !["spot", "perp"].includes(event.market_type) || !["websocket", "rest"].includes(event.source) || event.timing_provenance !== "OBSERVED_LIVE") throw new Error("invalid normalized public event semantics");
  if (event.venue !== worker.venue || event.market_type !== worker.market_type || !requiredLanes.includes(`${event.venue}|${event.market_type}|${event.symbol}|TRADE`)) throw new Error("normalized event escaped its configured worker lane");
  if (!event.source_event_key || Date.parse(event.available_time) < Date.parse(event.received_time)) throw new Error("invalid native identity or causal timing");
}
function delay(ms: number): Promise<void> { return new Promise((resolve) => setTimeout(resolve, ms)); }

function validateSourceFact(event: SourceFact, worker: Pick<VenueWorkerResult, "venue" | "market_type">): void {
  const required = ["schema_version", "source_family", "venue", "symbol", "instrument_id", "source", "source_channel", "source_event_key", "received_time", "available_time"];
  if (required.some((key) => !(key in event)) || !["option_trade", "option_instrument", "option_state", "market_state"].includes(event.source_family)) throw new Error("specialized event has unknown family or missing envelope fields");
  const expectedMarket = event.venue === "deribit" ? "option" : "state";
  if (event.venue !== worker.venue || worker.market_type !== expectedMarket || !["BTC", "ETH"].includes(event.symbol) || Date.parse(event.available_time) < Date.parse(event.received_time)) throw new Error("specialized event escaped its configured lane or causal envelope");
  if (event.source_family === "market_state" && event.venue !== "hyperliquid") throw new Error("market_state must be Hyperliquid");
  if (event.source_family !== "market_state" && event.venue !== "deribit") throw new Error("option facts must be Deribit");
}
function isTrade(event: FactualRecord): event is NormalizedPublicTrade { return event.schema_version === "workstation-normalized-public-trade-v1"; }
function factualLane(event: FactualRecord): string { return isTrade(event) ? `${event.venue}|${event.market_type}|${event.symbol}|TRADE` : `${event.venue}|${event.venue === "deribit" ? "option" : "state"}|${event.symbol}|${event.source_family.toUpperCase()}`; }

function validateWorkerStatus(status: WorkerStatus, worker: Pick<VenueWorkerResult, "venue" | "market_type">): void {
  if ((status.source !== worker.venue) || (status.source === "deribit" ? worker.market_type !== "option" || status.poll !== "full_state" : worker.market_type !== "state" || status.poll !== "market_state")
    || !status.snapshot_id || !Number.isFinite(Date.parse(status.completed_at)) || !Number.isSafeInteger(status.row_count) || status.row_count <= 0) throw new Error("specialized worker emitted an invalid status message");
}

function observeSpecializedError(line: string, result: VenueWorkerResult): void {
  const message = parseSpecializedPollError(line, result.venue);
  if (message !== null) result.latest_poll_error = message;
}

export function parseSpecializedPollError(line: string, source: Venue): string | null {
  if (!line.startsWith("SPECIALIZED_SOURCE_ERROR ")) return null;
  try {
    const value = JSON.parse(line.slice("SPECIALIZED_SOURCE_ERROR ".length)) as { source?: unknown; message?: unknown };
    return value.source === source && typeof value.message === "string" && value.message ? value.message : null;
  } catch { /* malformed child diagnostics remain non-authoritative */ }
  return null;
}

export function shouldFinalizePartition(force: boolean, depth: number, bytes: number, ageMs: number, policy: { window_minutes: number; max_rows: number; max_bytes: number }): boolean {
  if (depth === 0) return false;
  return force || depth >= policy.max_rows || bytes >= policy.max_bytes || ageMs >= policy.window_minutes * 60_000;
}

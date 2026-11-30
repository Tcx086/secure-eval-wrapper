import { randomUUID } from "node:crypto";
import { execFile } from "node:child_process";
import { access, mkdir, readdir } from "node:fs/promises";
import { statfs } from "node:fs/promises";
import path from "node:path";
import type { RuntimeConfig } from "./config.js";
import { atomicReplaceJson, atomicWriteJson, readJson } from "./fs-safe.js";
import { canonicalJson } from "./identity.js";
import { LandingCoordinator } from "./landing.js";
import { ProcessOwner } from "./process-owner.js";
import { PythonBridge } from "./python-bridge.js";
import { RecoveryManager } from "./recovery.js";
import { SpoolStore } from "./spool.js";
import { Supervisor, type SupervisorResult, type VenueWorkerResult, type WorkerStatus } from "./supervisor.js";
import type { FactualRecord, NormalizedPublicTrade } from "./types.js";

const MINIMUM_FREE_BYTES = 50 * 1024 ** 3;
const MAXIMUM_WINDOW_MS = 8 * 24 * 60 * 60_000;
const LIVE_HEALTH_INTERVAL_MS = 30_000;
const DERIBIT_FRESH_MS = 10 * 60_000;
const HYPERLIQUID_FRESH_MS = 3 * 60_000;

export interface ResearchRunContract {
  schema_version: "research-run-contract-v1";
  run_id: string;
  config: string;
  config_identity: string;
  canonical_commit: string;
  formal_start: string;
  formal_end: string;
  state_root: string;
  landing_root: string;
}

export interface ResearchRunInput {
  run_id: string;
  config: string;
  canonical_commit: string;
  formal_start: string;
  formal_end: string;
  state_root: string;
  landing_root: string;
}

export interface SpecializedProgress {
  deribit_full_state: { completed_at: string; row_count: number; snapshot_id: string } | null;
  hyperliquid_market_state: { BTC: string | null; ETH: string | null };
}

export type ResearchPhase = "BEFORE_WINDOW" | "IN_WINDOW" | "AFTER_WINDOW";

interface ResearchCounters {
  events: number;
  rows: number;
  files: number;
  causal_violations: number;
  quality_anomalies: Set<string>;
  last_trade_by_lane: Map<string, number>;
  specialized: SpecializedProgress;
}

interface AcquisitionResult extends SupervisorResult {
  pending_spool_batches: number;
  parquet_files_verified: number;
}

interface AcquisitionObservers {
  onEvent: (event: FactualRecord) => void;
  onBatch: (rows: number, files: number) => void;
  onStatus: (status: WorkerStatus) => void;
  onHealth: (workers: VenueWorkerResult[]) => Promise<void>;
}

interface ResearchRunDependencies {
  now?: () => number;
  wait?: (milliseconds: number) => Promise<void>;
  diskFree?: (root: string) => Promise<number>;
  acquire?: (config: RuntimeConfig, contract: ResearchRunContract, durationMs: number, observers: AcquisitionObservers) => Promise<AcquisitionResult>;
  recover?: (config: RuntimeConfig, contract: ResearchRunContract) => Promise<void>;
  freeze?: (config: RuntimeConfig, contract: ResearchRunContract) => Promise<Record<string, unknown>>;
}

interface ResearchPreparationDependencies {
  diskFree?: (root: string) => Promise<number>;
  canonicalCommit?: (repositoryRoot: string) => Promise<string>;
}

export function createResearchRunContract(input: ResearchRunInput, config: RuntimeConfig): ResearchRunContract {
  if (!/^[a-z0-9][a-z0-9-]{2,127}$/u.test(input.run_id)) throw new Error("invalid research run_id");
  if (!/^[0-9a-f]{40}$/u.test(input.canonical_commit)) throw new Error("invalid canonical_commit");
  const formalStart = canonicalUtc(input.formal_start, "formal_start");
  const formalEnd = canonicalUtc(input.formal_end, "formal_end");
  const duration = Date.parse(formalEnd) - Date.parse(formalStart);
  if (duration <= 0 || duration > MAXIMUM_WINDOW_MS) throw new Error("invalid research formal window");
  for (const [field, value] of [["config", input.config], ["state_root", input.state_root], ["landing_root", input.landing_root]] as const) {
    if (!path.isAbsolute(value)) throw new Error(`${field} must be absolute`);
  }
  if (path.basename(input.state_root).toLowerCase() !== input.run_id.toLowerCase()
    || path.basename(path.dirname(input.landing_root)).toLowerCase() !== input.run_id.toLowerCase()
    || path.basename(input.landing_root).toLowerCase() !== "raw-parquet") throw new Error("research roots must be isolated under run_id");
  if ([...config.specialized_workers].sort().join(",") !== ["deribit|option", "hyperliquid|state"].join(",")) throw new Error("research-run requires the explicit V2 specialized topology");
  return {
    schema_version: "research-run-contract-v1",
    run_id: input.run_id,
    config: path.resolve(input.config),
    config_identity: config.config_identity,
    canonical_commit: input.canonical_commit,
    formal_start: formalStart,
    formal_end: formalEnd,
    state_root: path.resolve(input.state_root),
    landing_root: path.resolve(input.landing_root)
  };
}

export function researchPhase(contract: Pick<ResearchRunContract, "formal_start" | "formal_end">, nowMs: number): ResearchPhase {
  return nowMs < Date.parse(contract.formal_start) ? "BEFORE_WINDOW" : nowMs < Date.parse(contract.formal_end) ? "IN_WINDOW" : "AFTER_WINDOW";
}

export function specializedFreshness(progress: SpecializedProgress, nowMs: number) {
  const freshness = (timestamp: string | null, maximumAge: number) => {
    const age_ms = timestamp === null ? null : Math.max(0, nowMs - Date.parse(timestamp));
    return { last_successful_at: timestamp, age_ms, state: age_ms !== null && age_ms <= maximumAge ? "FRESH" as const : timestamp === null ? "UNKNOWN" as const : "STALE" as const };
  };
  return {
    deribit: { ...freshness(progress.deribit_full_state?.completed_at ?? null, DERIBIT_FRESH_MS), latest_full_state_row_count: progress.deribit_full_state?.row_count ?? null, snapshot_id: progress.deribit_full_state?.snapshot_id ?? null },
    hyperliquid: {
      BTC: freshness(progress.hyperliquid_market_state.BTC, HYPERLIQUID_FRESH_MS),
      ETH: freshness(progress.hyperliquid_market_state.ETH, HYPERLIQUID_FRESH_MS)
    }
  };
}

export function researchVerdict(fatalErrors: string[], qualityAnomalies: string[]): { result: "CAPTURE_COMPLETED" | "CAPTURE_FAILED"; fatal_errors: string[]; quality_anomalies: string[] } {
  return { result: fatalErrors.length ? "CAPTURE_FAILED" : "CAPTURE_COMPLETED", fatal_errors: [...fatalErrors].sort(), quality_anomalies: [...qualityAnomalies].sort() };
}

export async function prepareResearchRun(config: RuntimeConfig, contract: ResearchRunContract, dependencies: ResearchPreparationDependencies = {}): Promise<Record<string, unknown>> {
  const diskFree = dependencies.diskFree ?? (async (root) => { const value = await statfs(root); return value.bavail * value.bsize; });
  const canonicalCommit = dependencies.canonicalCommit ?? readCanonicalCommit;
  await Promise.all([contract.config, config.paths.node_path, config.paths.python_path, config.paths.backtest_root, config.paths.workstation_root].map((target) => access(target)));
  await mkdir(contract.state_root, { recursive: true });
  await mkdir(contract.landing_root, { recursive: true });
  const freeBytes = await diskFree(contract.landing_root);
  const minimumFreeBytes = Math.max(MINIMUM_FREE_BYTES, config.disk.minimum_free_bytes);
  if (freeBytes < minimumFreeBytes) throw new Error("DISK_PREFLIGHT_FAILED");
  if (await canonicalCommit(path.dirname(config.paths.backtest_root)) !== contract.canonical_commit) throw new Error("canonical_commit does not match the prepared checkout");
  await ensureContract(contract);
  return { status: "PREPARED", contract, disk_free_bytes: freeBytes, minimum_free_bytes: minimumFreeBytes };
}

export async function runResearchRun(config: RuntimeConfig, contract: ResearchRunContract, dependencies: ResearchRunDependencies = {}): Promise<Record<string, unknown>> {
  const now = dependencies.now ?? Date.now;
  const wait = dependencies.wait ?? ((milliseconds) => new Promise((resolve) => setTimeout(resolve, milliseconds)));
  const diskFree = dependencies.diskFree ?? (async (root) => { const value = await statfs(root); return value.bavail * value.bsize; });
  const acquire = dependencies.acquire ?? acquireResearchWindow;
  const recover = dependencies.recover ?? recoverResearchSpool;
  const freeze = dependencies.freeze ?? freezeResearchCapture;
  await mkdir(contract.state_root, { recursive: true });
  await mkdir(contract.landing_root, { recursive: true });
  await ensureContract(contract);
  if (await exists(path.join(contract.state_root, "fatal.json"))) return { status: "TERMINAL_FATAL_NOOP", run_id: contract.run_id };
  if (await exists(path.join(contract.state_root, "completed.json"))) return { status: "COMPLETED_NOOP", run_id: contract.run_id };
  const freeBytes = await diskFree(contract.landing_root);
  if (freeBytes < Math.max(MINIMUM_FREE_BYTES, config.disk.minimum_free_bytes)) {
    const failure = { schema_version: "research-run-fatal-v1", run_id: contract.run_id, fatal_at: new Date(now()).toISOString(), errors: ["DISK_PREFLIGHT_FAILED"] };
    await atomicReplaceJson(path.join(contract.state_root, "fatal.json"), failure);
    return { result: "CAPTURE_FAILED", ...failure };
  }
  const launchCount = await recordProcessLaunch(contract.state_root, now());
  const counters: ResearchCounters = { events: 0, rows: 0, files: 0, causal_violations: 0, quality_anomalies: new Set(), last_trade_by_lane: new Map(), specialized: { deribit_full_state: null, hyperliquid_market_state: { BTC: null, ETH: null } } };
  let workers: VenueWorkerResult[] = [];
  let stopped = false;
  const stop = () => { stopped = true; };
  process.once("SIGINT", stop); process.once("SIGTERM", stop);
  try {
    let phase = researchPhase(contract, now());
    await writeCurrent(contract, phase === "BEFORE_WINDOW" ? "WAITING" : phase, launchCount, now());
    while (phase === "BEFORE_WINDOW" && !stopped) {
      await wait(Math.min(30_000, Date.parse(contract.formal_start) - now()));
      phase = researchPhase(contract, now());
    }
    if (stopped) throw new Error("research run stopped before acquisition");
    if (phase === "AFTER_WINDOW") {
      await recover(config, contract);
      if (!await hasParquet(contract.landing_root)) return { status: "FINALIZATION_NEEDED", run_id: contract.run_id };
      const frozen = await freeze(config, contract);
      await atomicReplaceJson(path.join(contract.state_root, "completed.json"), { schema_version: "research-run-completed-v1", run_id: contract.run_id, completed_at: new Date(now()).toISOString(), manifest_id: frozen.manifest_id });
      return { status: "CAPTURE_COMPLETED", run_id: contract.run_id, ...frozen };
    }

    const onHealth = async (currentWorkers: VenueWorkerResult[]) => {
      workers = currentWorkers;
      await writeHealth(contract, counters, workers, launchCount, now());
    };
    await onHealth([]);
    const result = await acquire(withRunState(config, contract.state_root), contract, Date.parse(contract.formal_end) - now(), {
      onEvent: (event) => observeResearchEvent(counters, event, config.restart.max_factual_gap_ms),
      onBatch: (rows, files) => { counters.rows += rows; counters.files += files; },
      onStatus: (status) => observeWorkerStatus(counters.specialized, status),
      onHealth
    });
    workers = result.workers;
    for (const lane of config.required_lanes) if (!counters.last_trade_by_lane.has(lane)) counters.quality_anomalies.add(`SOURCE_UNAVAILABLE:${lane}`);
    if (counters.specialized.deribit_full_state === null) counters.quality_anomalies.add("SOURCE_UNAVAILABLE:deribit|option|FULL_STATE");
    for (const symbol of ["BTC", "ETH"] as const) if (counters.specialized.hyperliquid_market_state[symbol] === null) counters.quality_anomalies.add(`SOURCE_UNAVAILABLE:hyperliquid|state|${symbol}`);
    const fatalErrors = [
      result.state === "DISK_PRESSURE" ? "DISK_EXHAUSTION" : null,
      result.state === "LANDING_BACKPRESSURE" ? "UNRECOVERABLE_DURABILITY_FAILURE" : null,
      result.pending_spool_batches > 0 ? "UNRECOVERED_SPOOL_BACKLOG" : null,
      result.parquet_files_verified !== result.landed_files.length ? "PARQUET_READBACK_FAILED" : null,
      counters.causal_violations > 0 ? "CAUSAL_TIMESTAMP_INVARIANT_CORRUPTION" : null,
      result.workers.some((worker) => worker.terminal_state === "TERMINAL_DEGRADED") ? "EXPLICIT_TERMINAL_RUNTIME_FAILURE" : null
    ].filter((value): value is string => value !== null);
    const verdict = researchVerdict(fatalErrors, [...counters.quality_anomalies]);
    const attempt = {
      schema_version: "research-run-attempt-v1",
      run_id: contract.run_id,
      process_launch: launchCount,
      formal_start: contract.formal_start,
      formal_end: contract.formal_end,
      finished_at: new Date(now()).toISOString(),
      events_received: counters.events,
      rows_landed: counters.rows,
      files_written: counters.files,
      workers: result.workers,
      specialized_freshness: specializedFreshness(counters.specialized, now()),
      ...verdict
    };
    await writeImmutable(path.join(contract.state_root, "reports", `attempt-${String(launchCount).padStart(3, "0")}.json`), attempt);
    if (verdict.result === "CAPTURE_FAILED") {
      await atomicReplaceJson(path.join(contract.state_root, "fatal.json"), { schema_version: "research-run-fatal-v1", run_id: contract.run_id, fatal_at: new Date(now()).toISOString(), errors: fatalErrors });
      await writeCurrent(contract, "FAILED", launchCount, now(), fatalErrors.join(","));
      return attempt;
    }
    const frozen = await freeze(config, contract);
    await atomicReplaceJson(path.join(contract.state_root, "completed.json"), { schema_version: "research-run-completed-v1", run_id: contract.run_id, completed_at: new Date(now()).toISOString(), manifest_id: frozen.manifest_id });
    await writeCurrent(contract, "COMPLETED", launchCount, now());
    await writeHealth(contract, counters, workers, launchCount, now(), false);
    return { ...attempt, ...frozen };
  } catch (error) {
    const message = error instanceof Error ? error.message : String(error);
    await atomicReplaceJson(path.join(contract.state_root, "recovery", "latest-error.json"), { run_id: contract.run_id, process_launch: launchCount, timestamp: new Date(now()).toISOString(), error: message });
    await writeCurrent(contract, "PROCESS_FAILED", launchCount, now(), message);
    throw error;
  } finally {
    process.removeListener("SIGINT", stop); process.removeListener("SIGTERM", stop);
  }
}

async function acquireResearchWindow(config: RuntimeConfig, contract: ResearchRunContract, durationMs: number, observers: AcquisitionObservers): Promise<AcquisitionResult> {
  const runConfig = withRunState(config, contract.state_root);
  const instance = `research:${contract.run_id}:${randomUUID()}`;
  const owner = new ProcessOwner(instance);
  const bridge = new PythonBridge(runConfig, owner);
  const supervisor = new Supervisor(runConfig, new LandingCoordinator(runConfig, bridge, contract.landing_root), owner, instance);
  const stop = () => supervisor.gracefulStop();
  process.once("SIGINT", stop); process.once("SIGTERM", stop);
  let pendingHealth: Promise<void> | null = null;
  const timer = setInterval(() => {
    if (pendingHealth !== null) return;
    pendingHealth = observers.onHealth(supervisor.workerResults()).catch((error: unknown) => console.error(`RESEARCH_HEALTH_DEGRADED: ${error instanceof Error ? error.message : String(error)}`)).finally(() => { pendingHealth = null; });
  }, LIVE_HEALTH_INTERVAL_MS);
  try {
    const result = await supervisor.runBounded("research-run", durationMs, Date.parse(contract.formal_end) - Date.parse(contract.formal_start), {
      acknowledge_after_landing: true,
      retain_records: false,
      on_event: observers.onEvent,
      on_worker_status: observers.onStatus,
      on_batch_landed: ({ landing }) => observers.onBatch(landing.rows_written, landing.files.length)
    });
    let verified = 0;
    for (let offset = 0; offset < result.landed_files.length; offset += 100) {
      const files = result.landed_files.slice(offset, offset + 100);
      await supervisor.landing.verify(files, `research-final-readback-${offset / 100 + 1}`);
      verified += files.length;
    }
    return { ...result, pending_spool_batches: (await supervisor.spool.listFinalizedPending()).length, parquet_files_verified: verified };
  } finally {
    clearInterval(timer);
    if (pendingHealth !== null) await pendingHealth;
    process.removeListener("SIGINT", stop); process.removeListener("SIGTERM", stop);
  }
}

async function recoverResearchSpool(config: RuntimeConfig, contract: ResearchRunContract): Promise<void> {
  const runConfig = withRunState(config, contract.state_root);
  const owner = new ProcessOwner(`research-recovery:${contract.run_id}`);
  const spool = new SpoolStore(path.join(contract.state_root, "raw-spool-v1"), config.spool.max_batches, config.spool.max_bytes);
  const recovery = await new RecoveryManager(spool).recover({ landing: new LandingCoordinator(runConfig, new PythonBridge(runConfig, owner), contract.landing_root), jobId: "research-final-recovery" });
  if (recovery.state !== "RECOVERY_COMPLETE") throw new Error("unrecovered finalized research spool batch");
}

async function freezeResearchCapture(config: RuntimeConfig, contract: ResearchRunContract): Promise<Record<string, unknown>> {
  const runConfig = withRunState(config, contract.state_root);
  const bridge = new PythonBridge(runConfig, new ProcessOwner(`research-freeze:${contract.run_id}`));
  return bridge.runModule("backtest.discovery.data.research_capture", ["--contract", path.join(contract.state_root, "contract.json"), "--landing-root", contract.landing_root, "--state-root", contract.state_root], "research-freeze", 30 * 60_000, "research capture freeze");
}

function observeResearchEvent(counters: ResearchCounters, event: FactualRecord, gapMs: number): void {
  counters.events += 1;
  if (Date.parse(event.available_time) < Date.parse(event.received_time)) counters.causal_violations += 1;
  if (event.schema_version === "workstation-normalized-public-trade-v1") observeTradeGap(counters, event, gapMs);
  else if (event.source_family === "market_state") counters.specialized.hyperliquid_market_state[event.symbol] = event.available_time;
}

function observeTradeGap(counters: ResearchCounters, event: NormalizedPublicTrade, gapMs: number): void {
  const lane = `${event.venue}|${event.market_type}|${event.symbol}|TRADE`;
  const current = Date.parse(event.received_time);
  const previous = counters.last_trade_by_lane.get(lane);
  if (previous !== undefined && current - previous > gapMs) counters.quality_anomalies.add(`TRADE_DELIVERY_GAP:${lane}:${current - previous}ms`);
  counters.last_trade_by_lane.set(lane, current);
}

function observeWorkerStatus(progress: SpecializedProgress, status: WorkerStatus): void {
  if (status.source === "deribit") progress.deribit_full_state = { completed_at: status.completed_at, row_count: status.row_count, snapshot_id: status.snapshot_id };
}

async function writeHealth(contract: ResearchRunContract, counters: ResearchCounters, workers: VenueWorkerResult[], launchCount: number, nowMs: number, processAlive = true): Promise<void> {
  const disk = await statfs(contract.landing_root);
  const freshness = specializedFreshness(counters.specialized, nowMs);
  const deribit = workers.find((worker) => worker.venue === "deribit" && worker.market_type === "option");
  const hyperliquid = workers.find((worker) => worker.venue === "hyperliquid" && worker.market_type === "state");
  const snapshot = {
    schema_version: "research-run-health-v1",
    run_id: contract.run_id,
    timestamp: new Date(nowMs).toISOString(),
    process_alive: processAlive,
    process_restart_count: Math.max(0, launchCount - 1),
    latest_fatal_error: null,
    events_received: counters.events,
    rows_landed: counters.rows,
    files_written: counters.files,
    disk_free: disk.bavail * disk.bsize,
    worker_states: workers.map((worker) => ({ venue: worker.venue, market_type: worker.market_type, connected: worker.connected, terminal_state: worker.terminal_state, latest_poll_error: worker.latest_poll_error ?? null })),
    specialized: {
      deribit: { ...freshness.deribit, lifecycle_connected: deribit?.connected ?? false, lifecycle_state: deribit?.terminal_state ?? "NOT_STARTED", latest_poll_error: deribit?.latest_poll_error ?? null },
      hyperliquid: { ...freshness.hyperliquid, latest_poll_error: hyperliquid?.latest_poll_error ?? null }
    }
  };
  await atomicReplaceJson(path.join(contract.state_root, "health", "live.json"), snapshot);
  const elapsedHours = Math.floor((nowMs - Date.parse(contract.formal_start)) / 3_600_000);
  const hourly = path.join(contract.state_root, "health", "hourly", `health-${String(elapsedHours).padStart(3, "0")}h.json`);
  if (elapsedHours > 0 && !await exists(hourly)) await atomicWriteJson(hourly, snapshot);
}

async function ensureContract(contract: ResearchRunContract): Promise<void> {
  const target = path.join(contract.state_root, "contract.json");
  if (await exists(target)) {
    if (canonicalJson(await readJson(target)) !== canonicalJson(contract)) throw new Error("research run contract identity mismatch");
    return;
  }
  await atomicWriteJson(target, contract);
}

async function recordProcessLaunch(stateRoot: string, nowMs: number): Promise<number> {
  const target = path.join(stateRoot, "recovery", "process-launches.json");
  const previous = await exists(target) ? await readJson<{ count: number }>(target) : { count: 0 };
  const count = previous.count + 1;
  await atomicReplaceJson(target, { schema_version: "research-process-launches-v1", count, last_started_at: new Date(nowMs).toISOString() });
  return count;
}

async function writeCurrent(contract: ResearchRunContract, status: string, launchCount: number, nowMs: number, error?: string): Promise<void> {
  await atomicReplaceJson(path.join(contract.state_root, "current-run.json"), { schema_version: "research-current-run-v1", run_id: contract.run_id, status, formal_start: contract.formal_start, formal_end: contract.formal_end, process_restart_count: Math.max(0, launchCount - 1), updated_at: new Date(nowMs).toISOString(), ...(error === undefined ? {} : { error }) });
}

async function writeImmutable(target: string, value: unknown): Promise<void> {
  try { await atomicWriteJson(target, value); }
  catch (error) {
    if (!(error instanceof Error) || !error.message.startsWith("immutable target") || canonicalJson(await readJson(target)) !== canonicalJson(value)) throw error;
  }
}

async function hasParquet(root: string): Promise<boolean> {
  try { return (await readdir(root, { recursive: true })).some((name) => String(name).endsWith(".parquet")); }
  catch (error) { if ((error as NodeJS.ErrnoException).code === "ENOENT") return false; throw error; }
}

async function exists(target: string): Promise<boolean> {
  try { await access(target); return true; }
  catch (error) { if ((error as NodeJS.ErrnoException).code === "ENOENT") return false; throw error; }
}

function withRunState(config: RuntimeConfig, stateRoot: string): RuntimeConfig {
  return { ...config, paths: { ...config.paths, state_root: stateRoot } };
}

function canonicalUtc(value: string, field: string): string {
  const milliseconds = Date.parse(value);
  if (!Number.isFinite(milliseconds) || !value.endsWith("Z")) throw new Error(`${field} must be an absolute UTC timestamp`);
  return new Date(milliseconds).toISOString();
}

function readCanonicalCommit(repositoryRoot: string): Promise<string> {
  return new Promise((resolve, reject) => execFile("git", ["-C", repositoryRoot, "rev-parse", "HEAD"], { encoding: "utf8" }, (error, stdout) => error ? reject(error) : resolve(stdout.trim())));
}

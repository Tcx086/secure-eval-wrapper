import { appendFile, mkdir, readFile } from "node:fs/promises";
import path from "node:path";
import { admitL2Paths } from "./path-admission.js";
import { execFileSync } from "node:child_process";
import { createHash } from "node:crypto";
import { loadConfig, configIdentity, type RuntimeConfig } from "./config.js";
import { loadL2Config } from "./l2-config.js";
import { L2_CAPTURE_MAX_DURATION_MS, L2CaptureRun, type L2CaptureReport } from "./l2-capture.js";
import { atomicReplaceJson, atomicWriteJson } from "./fs-safe.js";
import { LandingCoordinator } from "./landing.js";
import { PythonBridge } from "./python-bridge.js";
import { ProcessOwner } from "./process-owner.js";
import { Supervisor, type SupervisorResult } from "./supervisor.js";
import { sequenceIntegrityBlockers } from "./readiness.js";

// Certification validation policy; capture deadlines and bridge defaults are unchanged.
export function tradeFinalAuditTimeoutMs(durationMs: number): number {
  return durationMs <= 21_600_000 ? 600_000 : 1_800_000;
}

export function normalizationReadiness(l2Rejections: unknown, workers: unknown, l2Complete = false) {
  // SupervisorResult requires counters: legacy omissions are unknown, never proof of zero.
  const validCount = (count: unknown): count is number => typeof count === "number" && Number.isSafeInteger(count) && count >= 0;
  let total = 0;
  let valid = Array.isArray(workers) && workers.length > 0;
  for (const worker of Array.isArray(workers) ? workers : []) {
    if (worker?.normalization_evidence?.complete !== true) valid = false;
    if (!validCount(worker?.normalization_rejections)) valid = false;
    else total += worker.normalization_rejections;
  }
  valid &&= Number.isSafeInteger(total);
  const blockers = [];
  if ((validCount(l2Rejections) && l2Rejections > 0) || total > 0) blockers.push("SOURCE_NORMALIZATION_REJECTIONS");
  if (!validCount(l2Rejections) || !l2Complete || !valid) blockers.push("INVALID_NORMALIZATION_COUNTERS");
  return { normalization_rejections: valid ? total : null, readiness_blockers: blockers, normalization_result: blockers.length ? "FAIL" : "PASS" };
}

async function combinedConfig(profilePath: string, runId: string) {
  const profile = JSON.parse(await readFile(profilePath, "utf8"));
  if (profile.profile_name !== "microstructure-capture-v1" || JSON.stringify(profile.venues) !== '["binance","okx","bybit"]'
    || JSON.stringify(profile.symbols) !== '["BTCUSDT","ETHUSDT"]' || profile.trade_market_type !== "perp"
    || profile.failure_policy !== "independent_capture_combined_verdict" || profile.native_duplicate_policy !== "retain_receptions_fail_readiness_if_nonzero"
    || profile.trade_decimal_exactness_gap !== true) throw new Error("unsupported combined profile");
  const l2Config = await loadL2Config(path.resolve(path.dirname(profilePath), profile.l2_config));
  const baseTrades = await loadConfig(path.resolve(path.dirname(profilePath), profile.trade_config));
  const root = path.join(path.dirname(l2Config.paths.state_root), "microstructure-combined", runId);
  const l2 = { ...l2Config, paths: { ...l2Config.paths, state_root: root, dataset_root: root } };
  const admission = admitL2Paths(l2, "l2", { root, runId, trades: { ...baseTrades, specialized_workers: [], paths: { ...baseTrades.paths, state_root: path.join(root, "trades") } },
    rawRoot: path.join(root, "trades", "parquet") });
  return { profile, l2Config, baseTrades, root, l2, admission };
}

export async function preflightCombinedPaths(profilePath: string, runId: string) {
  return (await combinedConfig(profilePath, runId)).admission;
}

export async function runMicrostructureCapture(profilePath: string, runId: string, durationMs: number) {
  if (!/^[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}$/.test(runId) || !Number.isSafeInteger(durationMs) || durationMs < 1 || durationMs > L2_CAPTURE_MAX_DURATION_MS) throw new Error("invalid combined run id/duration");
  const { profile, l2Config, baseTrades, root, l2 } = await combinedConfig(profilePath, runId);
  await mkdir(path.dirname(root), { recursive: true });
  await mkdir(root); // A combined confirmation always has a fresh RunId.
  const repository = path.dirname(l2Config.paths.workstation_root);
  const git = (...args: string[]) => execFileSync("git", ["-c", `safe.directory=${repository.replaceAll("\\", "/")}`, ...args], { cwd: repository, encoding: "utf8", windowsHide: true }).trim();
  const commit = git("rev-parse", "HEAD");
  const sourceFiles = [...new Set([...git("ls-files").split(/\r?\n/), ...git("ls-files", "--others", "--exclude-standard").split(/\r?\n/)])]
    .filter((file) => /^(runtime\/(src|config|scripts)|workstation\/(apps|packages)|backtest\/discovery\/data)\//.test(file) && /\.(ts|py|json)$/.test(file)).sort();
  const hashes = async () => Object.fromEntries(await Promise.all(sourceFiles.map(async (file) => [file, createHash("sha256").update(await readFile(path.join(repository, file))).digest("hex")])));
  const sourceBefore = await hashes();
  await atomicWriteJson(path.join(root, "source-before.json"), sourceBefore);
  await atomicWriteJson(path.join(root, "driver-pid.json"), { pid: process.pid, started_at: Date.now() });
  const trades = { ...baseTrades, venues: l2Config.venues, specialized_workers: [],
    required_lanes: l2Config.venues.flatMap((venue) => l2Config.symbols.map((symbol) => `${venue}|perp|${symbol}|TRADE`)),
    paths: { ...baseTrades.paths, state_root: path.join(root, "trades"), database_root: root },
    metadata: { workstation_identity: commit, runtime_identity: commit } };
  trades.config_identity = configIdentity(trades);
  const started = Date.now();
  const contract = { schema_version: "microstructure-run-contract-v1", run_id: runId, commit_sha: commit,
    config_identity: configIdentity({ profile, l2, trades }), requested_duration: durationMs, start: new Date(started).toISOString(),
    profile, l2, trades, native_identity_policy: profile.native_duplicate_policy,
    lossless_scope: "received normalized events; disconnected exchange intervals are not recovered",
    trade_decimal_exactness_gap: true };
  await atomicWriteJson(path.join(root, "run-contract.json"), contract);
  const owner = new ProcessOwner(`trades:${runId}`);
  const bridge = new PythonBridge(trades, owner);
  const landing = new LandingCoordinator(trades, bridge, path.join(root, "trades", "parquet"));
  const supervisor = new Supervisor(trades, landing, owner, `trades:${runId}`);
  const lanes = new Map(trades.required_lanes.map((lane) => [lane, { captured: 0, persisted: 0, first_received: null as string | null, last_received: null as string | null, max_interarrival_ms: 0 }]));
  let telemetryQueue = Promise.resolve();
  let telemetryFailure: string | null = null;
  let samples = 0;
  const tradeLifecycle = { capture_state: "RUNNING", capture_result: "PENDING", capture_error: null as string | null,
    capture_failed_at: null as string | null, terminal_reason: null as string | null };
  const tradeFailed = (error: unknown, reason: string) => {
    if (tradeLifecycle.capture_state === "CAPTURE_ABORTED") return;
    Object.assign(tradeLifecycle, { capture_state: "CAPTURE_ABORTED", capture_result: "FAIL",
      capture_error: String(error).slice(0, 1000), capture_failed_at: new Date().toISOString(), terminal_reason: reason });
  };
  const record = (file: string, value: unknown) => {
    telemetryQueue = telemetryQueue.then(() => appendFile(path.join(root, file), `${JSON.stringify(value)}\n`)).catch((error) => { telemetryFailure ??= String(error); });
  };
  const sample = async () => {
    let l2Status: unknown = null;
    try { l2Status = JSON.parse(await readFile(path.join(root, "l2", "status.json"), "utf8")); }
    catch (error) { if ((error as NodeJS.ErrnoException).code !== "ENOENT") throw error; }
    const pending = [...supervisor.pending.values()];
    const value = { elapsed_ms: Date.now() - started, at: new Date().toISOString(), node_memory: process.memoryUsage(), cpu: process.cpuUsage(),
      l2: l2Status, trades: { ...tradeLifecycle, lanes: Object.fromEntries(lanes), queue_rows: supervisor.queue.depth, queue_bytes: supervisor.queue.bytes,
        temporal_diagnostics: supervisor.temporalDiagnostics,
        spool_rows: pending.reduce((n, b) => n + b.rows, 0), spool_bytes: pending.reduce((n, b) => n + b.bytes, 0),
        max_spool_age_ms: pending.reduce((age, b) => Math.max(age, Date.now() - Date.parse(b.created_at_utc)), 0),
        pending_batches: pending.length, hot_status_pending_filesystem_reads: 0, owned_pids: owner.ownedPids() } };
    record("telemetry.jsonl", value);
    if (samples++ % 30 === 0) record("five-minute-summaries.jsonl", value);
  };
  let sampling = Promise.resolve();
  const tick = () => {
    sampling = sampling.then(sample).catch(error => { telemetryFailure ??= String(error); });
    return sampling;
  };
  await tick();
  const timer = setInterval(() => { void tick(); }, 10_000);
  let finalizationStage = "CAPTURE_AND_L2_FINALIZATION";
  try {
    const [l2Result, tradeResult] = await Promise.allSettled([
      new L2CaptureRun(l2, "l2").run(durationMs),
      supervisor.runBounded(`trades:${runId}`, durationMs, L2_CAPTURE_MAX_DURATION_MS, {
        acknowledge_after_landing: true, retain_records: false, retain_batch_history: false,
        on_event: (event) => {
          if (event.schema_version !== "workstation-normalized-public-trade-v1") throw new Error("non-trade in combined trade lane");
          const lane = lanes.get(`${event.venue}|${event.market_type}|${event.symbol}|TRADE`);
          if (!lane) throw new Error("unexpected combined trade lane");
          lane.captured++;
          if (lane.last_received) lane.max_interarrival_ms = Math.max(lane.max_interarrival_ms, Date.parse(event.received_time) - Date.parse(lane.last_received));
          lane.first_received ??= event.received_time; lane.last_received = event.received_time;
        },
        on_batch_landed: ({ landing: output }) => { for (const [key, rows] of Object.entries(output.rows_by_lane)) lanes.get(key)!.persisted += rows; },
        on_diagnostic: (event) => record("trade-source-diagnostics.jsonl", event),
        on_worker_terminal_failure: async (worker) => {
          tradeFailed(`Required trade worker ${worker.venue}|${worker.market_type}: ${worker.terminal_state}`, "trade_worker_terminal");
          record("trade-source-diagnostics.jsonl", { type: "WORKER_TERMINAL_FAILURE", timestamp: new Date().toISOString(),
            venue: worker.venue, market_type: worker.market_type, terminal_state: worker.terminal_state, coverage: worker.coverage });
          await tick(); await telemetryQueue;
        },
        on_fatal: async (error) => {
          tradeFailed(error, "trade_pipeline");
          await tick(); await telemetryQueue;
          const e = error as NodeJS.ErrnoException;
          await atomicReplaceJson(path.join(root, "trades", "storage-fatal-incident.json"), { timestamp: new Date().toISOString(), event: "CAPTURE_ABORT", capture_state: "CAPTURE_ABORTED", operation: "trade_pipeline", lane: "trades", batch_id: null,
            path: e.path ?? null, code: e.code ?? null, errno: e.errno ?? null, syscall: e.syscall ?? null, message: e.message, stack: e.stack ?? null,
            pending_ledger: [...supervisor.pending.values()], owned_pids: owner.ownedPids(), lanes: Object.fromEntries(lanes) });
        }
      }).then(async result => {
        if (result.state !== "HEALTHY") tradeFailed("Trade capture ended without healthy coverage", "trade_coverage");
        else if (tradeLifecycle.capture_state !== "CAPTURE_ABORTED") Object.assign(tradeLifecycle, { capture_state: "COMPLETED", capture_result: "PASS", terminal_reason: "requested_duration_complete" });
        await tick(); await telemetryQueue;
        return result;
      }, async error => {
        tradeFailed(error, "trade_capture");
        await tick(); await telemetryQueue;
        throw error;
      })
    ]);
    clearInterval(timer); await tick(); await telemetryQueue;
    const l2Report = l2Result.status === "fulfilled" ? { ...l2Result.value, run_id: runId } : { result: "FAILED", error: String(l2Result.reason) };
    const tradeReport = tradeResult.status === "fulfilled" ? tradeResult.value : { state: "FAILED", error: String(tradeResult.reason), workers: supervisor.workerResults() };
    return await finalizeMicrostructureCapture({ root, runId, durationMs, started, commit, sourceBefore, hashes, git,
      l2Report, tradeReport, trades, lanes, tradeLifecycle, telemetryFailure, supervisor, bridge, landing,
      stage: value => { finalizationStage = value; } });
  } catch (error) {
    const failure = { schema_version: "microstructure-terminal-failure-v1", run_id: runId,
      result: "FAIL", readiness_result: "FAIL", stage: finalizationStage,
      pid: process.pid, parent_pid: process.ppid, at: new Date().toISOString(),
      error: String(error).slice(0, 4000) };
    // A separate immutable record survives failure of the normal terminal report.
    try { await atomicWriteJson(path.join(root, "terminal-failure.json"), failure); }
    catch (publicationError) {
      process.stderr.write(`${JSON.stringify({ ...failure, evidence_error: String(publicationError).slice(0, 1000) })}\n`);
    }
    throw error;
  } finally { clearInterval(timer); await sampling; await telemetryQueue; }
}

// Shared by live capture and the offline lifetime reproducer. This does not acquire data.
export async function finalizeMicrostructureCapture({ root, runId, durationMs, started, commit, sourceBefore, hashes, git,
  l2Report, tradeReport, trades, lanes, tradeLifecycle, telemetryFailure, supervisor, bridge, landing, stage }: {
  root: string; runId: string; durationMs: number; started: number; commit: string;
  sourceBefore: Record<string, string>; hashes: () => Promise<Record<string, string>>; git: (...args: string[]) => string;
  l2Report: L2CaptureReport | { result: string; error: string };
  tradeReport: SupervisorResult | { state: string; error: string; workers: SupervisorResult["workers"] };
  trades: RuntimeConfig;
  lanes: Map<string, { captured: number; persisted: number; first_received: string | null; last_received: string | null; max_interarrival_ms: number }>;
  tradeLifecycle: { capture_state: string; capture_result: string; capture_error: string | null; capture_failed_at: string | null; terminal_reason: string | null };
  telemetryFailure: string | null; supervisor: Supervisor; bridge: PythonBridge; landing: LandingCoordinator;
  stage: (value: string) => void;
}) {
    stage("NATIVE_REPORT_PUBLICATION");
    await atomicReplaceJson(path.join(root, "l2-report.json"), l2Report);
    await atomicReplaceJson(path.join(root, "trade-report.json"), tradeReport);
    const finalizationErrors: string[] = [];
    let sourceChanged = true;
    let finalSpool: number | null = null;
    stage("SPOOL_VERIFICATION");
    try { finalSpool = (await supervisor.spool.listFinalizedPending()).length; }
    catch (error) { finalizationErrors.push(`final-spool: ${String(error).slice(0, 1000)}`); }
    let audit: Record<string, unknown>;
    let auditError: string | null = null;
    stage("TRADE_AUDIT");
    try {
      audit = await bridge.runModule("backtest.discovery.data.microstructure_trade_audit", ["--root", landing.landingRoot], "trade-final-audit", tradeFinalAuditTimeoutMs(durationMs));
      if (audit.result !== "PASS") auditError = JSON.stringify(audit.errors ?? "audit returned FAIL").slice(0, 1000);
    } catch (error) {
      auditError = String(error).slice(0, 1000);
      audit = { result: "FAIL", rows: null, duplicate_native_identities: null, invalid_files: null, rows_by_lane: null, errors: [auditError] };
    }
    try { await atomicReplaceJson(path.join(root, "trade-audit.json"), audit); }
    catch (error) { finalizationErrors.push(`trade-audit publication: ${String(error).slice(0, 1000)}`); }
    stage("SOURCE_HASH_VERIFICATION");
    try {
      const sourceAfter = await hashes();
      await atomicWriteJson(path.join(root, "source-after.json"), sourceAfter);
      sourceChanged = JSON.stringify(sourceBefore) !== JSON.stringify(sourceAfter) || git("rev-parse", "HEAD") !== commit;
    } catch (error) { finalizationErrors.push(`source-after: ${String(error).slice(0, 1000)}`); }
    const lanePass = [...lanes.entries()].every(([key, lane]) => lane.captured > 0 && lane.captured === lane.persisted
      && (audit.rows_by_lane as Record<string, number> | undefined)?.[key] === lane.captured
      && lane.last_received !== null && Date.parse(lane.last_received) >= started + durationMs - 60_000);
    const l2CapturePass = ("capture_result" in l2Report ? l2Report.capture_result : l2Report.result) === "PASS";
    const tradeCoveragePass = "workers" in tradeReport && trades.required_lanes.every(lane => {
      const [venue, market] = lane.split("|");
      return tradeReport.workers.some(worker => worker.venue === venue && worker.market_type === market && worker.coverage?.result === "PASS"
        && worker.coverage.requested_deadline - worker.coverage.requested_start >= durationMs);
    });
    const captureResult = l2CapturePass && tradeReport.state === "HEALTHY" && tradeCoveragePass && lanePass && finalSpool === 0
      && audit.result === "PASS" && !sourceChanged && finalizationErrors.length === 0 ? "PASS" : "FAIL";
    const maintenanceResult = "maintenance_result" in l2Report ? l2Report.maintenance_result : l2Report.result === "PASS" ? "PASS" : "FAIL";
    const normalization = normalizationReadiness("normalization_rejections" in l2Report ? l2Report.normalization_rejections : undefined, tradeReport.workers,
      "normalization_evidence" in l2Report && (l2Report.normalization_evidence as { complete?: boolean })?.complete === true);
    const sequenceBlockers = sequenceIntegrityBlockers("lanes" in l2Report ? l2Report.lanes : undefined);
    const accountingResult = captureResult === "PASS" && maintenanceResult === "PASS" && ("accounting_result" in l2Report && l2Report.accounting_result === "PASS") && normalization.normalization_result === "PASS" && sequenceBlockers.length === 0 ? "PASS" : "FAIL";
    const observabilityResult = telemetryFailure || ("observability_result" in l2Report && l2Report.observability_result === "FAIL") ? "FAIL" : "PASS";
    const readinessResult = accountingResult === "PASS" && observabilityResult === "PASS" ? "PENDING_VALIDATION" : "FAIL";
    const result = { run_id: runId, root, requested_duration: durationMs, actual_duration: Date.now() - started,
      result: readinessResult, observability_result: observabilityResult, capture_result: captureResult, maintenance_result: maintenanceResult, readiness: readinessResult, readiness_result: readinessResult,
      accounting_result: accountingResult, normalization_result: normalization.normalization_result,
      readiness_blockers: [...normalization.readiness_blockers, ...sequenceBlockers, ...(auditError ? ["TRADE_FINAL_AUDIT_FAILED"] : []), ...(finalizationErrors.length ? ["FINALIZATION_FAILED"] : [])],
      readiness_audit: "REQUIRED_L2_REPLAY_AND_MEMORY",
      trade_audit_result: audit.result === "PASS" ? "PASS" : "FAIL", trade_audit_error: auditError, finalization_errors: finalizationErrors,
      l2: l2Report, trades: { ...tradeLifecycle, normalization_rejections: normalization.normalization_rejections, lanes: Object.fromEntries(lanes), final_spool: finalSpool, audit }, telemetry_error: telemetryFailure,
      commit_sha: commit, end: new Date().toISOString(), source_changed_during_soak: sourceChanged };
    stage("TERMINAL_REPORT_PUBLICATION");
    try { await atomicReplaceJson(path.join(root, "combined-report.json"), result); }
    catch (error) {
      throw new Error(`${auditError ? `Trade final audit: ${auditError}; ` : ""}combined-report publication: ${String(error).slice(0, 1000)}`, { cause: error });
    }
    return result;
}

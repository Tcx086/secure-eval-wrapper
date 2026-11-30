import { randomUUID } from "node:crypto";
import path from "node:path";
import type { RuntimeConfig } from "./config.js";
import { atomicReplaceJson } from "./fs-safe.js";
import { LandingCoordinator } from "./landing.js";
import { ProcessOwner } from "./process-owner.js";
import { PythonBridge } from "./python-bridge.js";
import { Supervisor, type SupervisorResult, type VenueWorkerResult } from "./supervisor.js";

export type PreflightWorkerState = "CONNECTED_ACTIVE" | "CONNECTED_NO_EVENTS" | "FAILED";

export interface SimplePreflightReport {
  schema_version: "simple-factual-preflight-v1";
  started_at: string;
  finished_at: string;
  duration_ms: number;
  result: "PASS" | "FAIL";
  workers: Array<{
    venue: string;
    market_type: string;
    state: PreflightWorkerState;
    connected: boolean;
    subscriptions_accepted: boolean;
    events: number;
    reasons: string[];
  }>;
  active_workers: number;
  connected_no_event_workers: number;
  failed_workers: number;
  events: number;
  rows_landed: number;
  files_written: number;
  parquet_roundtrip: boolean;
  causal_violations: number;
  failure: string | null;
}

export function evaluateSimplePreflight(
  result: Pick<SupervisorResult, "started_at" | "finished_at" | "duration_ms" | "workers" | "events" | "spool_batches" | "landed_files">,
  causalViolations = 0,
  pipelineFailure: string | null = null,
  parquetRoundtrip = result.events === 0 || result.landed_files.length > 0
): SimplePreflightReport {
  const rows = result.spool_batches.reduce((total, batch) => total + batch.landing.rows_written, 0);
  const workers = result.workers.map((worker) => classifyWorker(worker, pipelineFailure));
  const failures = [
    pipelineFailure,
    causalViolations > 0 ? "AVAILABLE_TIME_PRECEDES_RECEIVED_TIME" : null,
    result.events > 0 && rows === 0 ? "EVENTS_NOT_LANDED" : null,
    rows > 0 && result.landed_files.length === 0 ? "PARQUET_NOT_WRITTEN" : null,
    !parquetRoundtrip ? "PARQUET_READBACK_FAILED" : null,
    workers.some((worker) => worker.state === "FAILED") ? "WORKER_FAILED" : null
  ].filter((value): value is string => value !== null);
  return {
    schema_version: "simple-factual-preflight-v1",
    started_at: result.started_at,
    finished_at: result.finished_at,
    duration_ms: result.duration_ms,
    result: failures.length === 0 ? "PASS" : "FAIL",
    workers,
    active_workers: workers.filter((worker) => worker.state === "CONNECTED_ACTIVE").length,
    connected_no_event_workers: workers.filter((worker) => worker.state === "CONNECTED_NO_EVENTS").length,
    failed_workers: workers.filter((worker) => worker.state === "FAILED").length,
    events: result.events,
    rows_landed: rows,
    files_written: result.landed_files.length,
    parquet_roundtrip: parquetRoundtrip,
    causal_violations: causalViolations,
    failure: failures[0] ?? null
  };
}

export async function runSimplePreflight(config: RuntimeConfig, durationMs = 120_000): Promise<SimplePreflightReport> {
  if (!Number.isSafeInteger(durationMs) || durationMs <= 0 || durationMs > 180_000) throw new Error("invalid preflight duration");
  const instance = `preflight:${randomUUID()}`;
  const owner = new ProcessOwner(instance);
  const bridge = new PythonBridge(config, owner);
  const supervisor = new Supervisor(config, new LandingCoordinator(config, bridge), owner, instance);
  let causalViolations = 0;
  let result: SupervisorResult;
  let failure: string | null = null;
  try {
    result = await supervisor.runBounded("simple-preflight", durationMs, 180_000, {
      acknowledge_after_landing: true,
      retain_records: false,
      on_event: (event) => {
        if (Date.parse(event.available_time) < Date.parse(event.received_time)) causalViolations += 1;
      }
    });
  } catch (error) {
    failure = error instanceof Error ? error.message : String(error);
    const now = new Date().toISOString();
    result = {
      runtime_instance_id: instance,
      started_at: now,
      finished_at: now,
      duration_ms: 0,
      workers: supervisor.workerResults(),
      events: supervisor.workerResults().reduce((sum, worker) => sum + worker.events, 0),
      bytes: 0,
      spool_batches: [],
      landed_files: [],
      watermarks: [],
      disk_free_bytes: 0,
      max_queue_depth: supervisor.maxQueueDepth,
      max_landing_latency_ms: supervisor.maxLandingLatencyMs,
      state: "DEGRADED"
    };
  }
  let parquetRoundtrip = result.landed_files.length === 0;
  if (failure === null && result.landed_files.length > 0) {
    try {
      await supervisor.landing.verify(result.landed_files, "preflight-parquet-readback");
      parquetRoundtrip = true;
    } catch (error) {
      failure = error instanceof Error ? error.message : String(error);
    }
  }
  const report = evaluateSimplePreflight(result, causalViolations, failure, parquetRoundtrip);
  await atomicReplaceJson(path.join(config.paths.state_root, "preflight.json"), report);
  return report;
}

function classifyWorker(worker: VenueWorkerResult, pipelineFailure: string | null) {
  const subscriptionsAccepted = worker.subscription_errors === 0
    && worker.subscription_acknowledgements >= worker.subscription_channels_sent.length;
  const reasons = [
    pipelineFailure,
    !worker.connected ? "NOT_CONNECTED" : null,
    !subscriptionsAccepted ? "SUBSCRIPTION_NOT_ACCEPTED" : null,
    worker.normalization_rejections > 0 ? "NORMALIZATION_ERROR" : null,
    worker.source_identity_blocked > 0 ? "SOURCE_IDENTITY_MISSING" : null,
    worker.connection_errors > 0 ? "CONNECTION_ERROR" : null,
    worker.terminal_state === "TERMINAL_DEGRADED" ? "TERMINAL_DEGRADED" : null
  ].filter((value): value is string => value !== null);
  return {
    venue: worker.venue,
    market_type: worker.market_type,
    state: reasons.length ? "FAILED" as const : worker.events > 0 ? "CONNECTED_ACTIVE" as const : "CONNECTED_NO_EVENTS" as const,
    connected: worker.connected,
    subscriptions_accepted: subscriptionsAccepted,
    events: worker.events,
    reasons
  };
}

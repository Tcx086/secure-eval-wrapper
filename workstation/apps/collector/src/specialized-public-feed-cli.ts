import { continuousDeadline } from "./continuous-deadline";
import { DERIBIT_OPTION_CHANNELS, pollDeribitOptions, pollHyperliquid, runCadencedPoll, runDeribitOptionTrades, sourceErrorDiagnostic, type SourceFactV2 } from "./specialized-public-feed";
import { randomUUID } from "node:crypto";
import { BoundedJsonOutput } from "./bounded-json-output";
import { HourlyBarrier } from "./hourly-barrier";
import { DeribitBarriers } from "./deribit-barriers";
import { redactConnectionDiagnostic } from "./ws/connection-evidence";

import { canaryDeadline } from "./canary-deadline";
import { fundingSidecarStatus, saveFundingEvidence } from "./funding-evidence";

const args = parseArgs(process.argv.slice(2));
const controller = new AbortController();
let connected = false;
let socketConnected = false;
let events = 0;
let errors = 0;
let normalizationErrors = 0;
let transportErrors = 0;
let errorLogWindow = Date.now(), errorLogCount = 0, suppressedSourceErrors = 0;
const sessionId = randomUUID();
const onDiagnostic = (event: Record<string, unknown>) => {
  if (event.event_type === "WS_SUBSCRIBE_ACK") isolated?.socketReady({ lanes: { source: {
    cycle_id: String(event.connection_id), connected_ms: Date.parse(String(event.utc)), ready_ms: Date.parse(String(event.utc)) } } });
  process.stderr.write(`SOURCE_DIAG ${JSON.stringify(redactConnectionDiagnostic({ source: args.source, session_id: sessionId, capability: args.source === "deribit" ? "OPTION_FEED" : "MARKET_STATE", ...event }))}\n`);
};
let stdoutBackpressure = false;
const startedMs = Date.now();
const deadline = canaryDeadline(args.maxRuntimeMs);
let deadlineReached = false;
let polling = false;
const output = new BoundedJsonOutput(process.stdout, error => {
  stdoutBackpressure = true;
  barrier.reject();
  isolated?.reject("all");
  onDiagnostic({ event_type: "OUTPUT_FAILED", reason: error.message });
  controller.abort();
});
const write = (value: unknown) => {
  try { output.write(value); }
  catch (error) { if (!output.failure) throw error; }
};
const barrier = new HourlyBarrier(args.source, write, startedMs);
const isolated = args.source === "deribit" && barrier.schema === "v2-producer-barrier-v2"
  ? new DeribitBarriers(startedMs, write, barrier.enabled) : null;
const markLive = () => barrier.live({ lanes: { source: { cycle_id: sessionId, connected_ms: startedMs, ready_ms: Date.now() } } });
const publish = (final = false) => isolated ? isolated.publish(Date.now(), !polling, { connected, errors, polling }, final)
  : barrier.publish(Date.now(), !polling && (connected || final), { connected, errors, polling }, final);
const barrierTimer = setInterval(() => publish(), 250);
const emit = (event: SourceFactV2) => {
  barrier.observe(Date.parse(event.available_time));
  isolated?.observe(event.source_family, Date.parse(event.available_time));
  if (args.source === "hyperliquid" && !connected) { connected = true; markLive(); }
  events += 1;
  write({ type: "event", event });
};
const emitPolled = async (event: SourceFactV2) => {
  emit(event);
  if (process.stdout.writableNeedDrain) await output.flush();
};
const emitStatus = (status: Record<string, unknown>) => {
  write({ type: "status", ...status });
  isolated?.pollReady({ lanes: { source: { cycle_id: sessionId, connected_ms: startedMs, ready_ms: Date.now() } } });
  if (barrier.schema === "v2-producer-barrier-v2" && !connected && (args.source === "hyperliquid" || socketConnected)) {
    connected = true; markLive();
  }
};
const onError = (error: unknown, scope: "poll" | "socket" = "poll") => {
  barrier.reject();
  isolated?.reject(scope);
  if (barrier.schema === "v2-producer-barrier-v2") connected = false;
  errors += 1;
  const detail = sourceErrorDiagnostic(error);
  if (detail.classification === "NORMALIZATION_ERROR" || detail.classification === "SOURCE_PROCESSING_ERROR") normalizationErrors++;
  else transportErrors++;
  if (Date.now()-errorLogWindow >= 60_000) { errorLogWindow = Date.now(); errorLogCount = 0; }
  if (errorLogCount++ < 60) process.stderr.write(`SPECIALIZED_SOURCE_ERROR ${JSON.stringify(redactConnectionDiagnostic({ source: args.source, session_id: sessionId, capability: args.source === "deribit" ? "OPTION_FEED" : "MARKET_STATE", suppressed_source_errors: suppressedSourceErrors, ...detail }))}\n`);
  else suppressedSourceErrors++;
};
const renewable=continuousDeadline();
let stopTimer: ReturnType<typeof setTimeout> | undefined;
const checkDeadline=()=>{
  let remaining:number;
  try { remaining=renewable ? renewable()-Date.now() : (deadline ?? startedMs+args.maxRuntimeMs)-Date.now(); }
  catch { controller.abort(); return; }
  if (remaining<=0) { deadlineReached=true;controller.abort();return; }
  stopTimer=setTimeout(checkDeadline,Math.min(remaining,1000));
};
checkDeadline();
const plannedStop = () => { deadlineReached = deadline !== undefined && Date.now() >= deadline; controller.abort(); };
if (deadline !== undefined) process.on("SIGUSR2", plannedStop);
const stop = () => controller.abort();
process.once("SIGINT", stop);
process.once("SIGTERM", stop);

try {
  if (args.source === "deribit") {
    await Promise.all([
      runCadencedPoll({ intervalMs: args.intervalMs, signal: controller.signal, onError, onDiagnostic, task: async (scheduledBoundary) => {
        polling = true;
        let rows = 0;
        try { await pollDeribitOptions({ scheduledBoundary, emit: async (fact) => { await emitPolled(fact); rows += 1; }, timeoutMs: args.timeoutMs, signal: controller.signal }); }
        finally { polling = false; }
        emitStatus({ source: "deribit", poll: "full_state", snapshot_id: `deribit-options:${scheduledBoundary}`, completed_at: new Date().toISOString(), row_count: rows });
      } }),
      runDeribitOptionTrades({ emit, signal: controller.signal, onError: error => onError(error, "socket"), onDiagnostic, sessionId, onConnected: () => { socketConnected = true; connected = true; markLive(); },
        onDisconnected: () => { socketConnected = false; connected = false; isolated?.reject("socket"); if (barrier.schema === "v2-producer-barrier-v2") barrier.reject(); } })
    ]);
  } else {
    await runCadencedPoll({ intervalMs: args.intervalMs, signal: controller.signal, onError, onDiagnostic, task: async (scheduledBoundary) => {
      polling = true;
      let rows = 0;
      try { await pollHyperliquid({ scheduledBoundary, emit: (fact) => { rows += 1; emit(fact); }, timeoutMs: args.timeoutMs, signal: controller.signal,
        fundingEvidence: async (raw, received) => {
          const root = process.env.FACTORY_FUNDING_ROOT;
          if (!root) return;
          try { await saveFundingEvidence(root, raw, received); await fundingSidecarStatus(root, received, null); }
          catch (error) {
            const reason = String(error).slice(0, 500);
            await fundingSidecarStatus(root, received, reason).catch(() => {});
            process.stderr.write(`FUNDING_SIDECAR_FAILED ${JSON.stringify({ received, reason })}\n`);
          }
        } }); }
      finally { polling = false; }
      emitStatus({ source: "hyperliquid", poll: "market_state", snapshot_id: `hyperliquid-state:${scheduledBoundary}`, completed_at: new Date().toISOString(), row_count: rows });
    } });
  }
} finally {
  clearInterval(barrierTimer);
  if (!deadlineReached || stdoutBackpressure) isolated?.reject("all");
  if (!deadlineReached || !connected || (barrier.schema === "v2-producer-barrier-v1" && errors) || stdoutBackpressure) barrier.reject();
  publish(true);
  clearTimeout(stopTimer);
  process.removeListener("SIGINT", stop);
  process.removeListener("SIGTERM", stop);
  try { await output.flush(); } catch { /* The latched output failure is reported below. */ }
  process.exitCode = output.failure ? 3 : 0;
  const channels = args.source === "deribit" ? DERIBIT_OPTION_CHANNELS : ["info/metaAndAssetCtxs"];
  const finishedMs = Date.now();
  process.stderr.write(`${JSON.stringify({ type: "session_report", report: { rejected_invalid_event: 0, session: { startedAt: new Date(startedMs).toISOString(), finishedAt: new Date(finishedMs).toISOString(), durationMs: finishedMs-startedMs, stopReason: deadlineReached ? "max_runtime_reached" : "user_interrupt", venues: [{ connected, subscribeAcks: connected ? channels.length : 0, subscriptionChannelsSent: channels, subscriptionChannelsAcknowledged: connected ? channels : [], subscriptionErrors: 0, transportInterruptions: transportErrors, normalizationErrors, connectionErrors: [] }] }, emitted_events: events }, stdout_backpressure: stdoutBackpressure, output_failure: output.failure?.message ?? null, output_pressure: output.pressure })}\n`);
  process.removeListener("SIGUSR2", plannedStop);
}

function parseArgs(values: string[]) {
  const parsed = new Map<string, string>();
  for (let index = 0; index < values.length; index += 2) {
    const key = values[index]; const value = values[index + 1];
    if (!key?.startsWith("--") || value === undefined || parsed.has(key)) throw new Error("invalid specialized feed arguments");
    parsed.set(key, value);
  }
  const source = parsed.get("--source");
  if (source !== "deribit" && source !== "hyperliquid") throw new Error("invalid --source");
  const maxRuntimeMs = positive(parsed.get("--max-runtime-ms"), "max runtime");
  const intervalMs = positive(parsed.get("--interval-ms"), "interval");
  const timeoutMs = positive(parsed.get("--timeout-ms"), "timeout");
  return { source, maxRuntimeMs, intervalMs, timeoutMs };
}
function positive(value: string | undefined, field: string): number { const number = Number(value); if (!Number.isSafeInteger(number) || number <= 0) throw new Error(`${field} must be positive`); return number; }

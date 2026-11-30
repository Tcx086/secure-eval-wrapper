import { canaryDeadline } from "./canary-deadline";
import path from "node:path";
import { pathToFileURL } from "node:url";
import { monitorEventLoopDelay, PerformanceObserver, performance } from "node:perf_hooks";
import { runWsLiveSmoke, type WsLiveSmokeVenue } from "./ws/live-smoke-runner";
import {
  L2LiveCanarySession,
  webSocketPayloadToUtf8Text,
  type L2CanaryConnectEvent,
  type L2CanaryRawFrame,
  type L2LiveCanaryReport,
  type L2LiveCanaryTransport
} from "./ws/l2/live-canary";
import type { L2Symbol, L2Venue } from "./ws/l2/types";
import { HourlyBarrier } from "./hourly-barrier";
import { BoundedJsonOutput } from "./bounded-json-output";

let output: BoundedJsonOutput | undefined;

const ALL_SYMBOLS = ["BTCUSDT", "ETHUSDT"] as const;

class TwoSymbolL2Transport implements L2LiveCanaryTransport {
  barrier?: HourlyBarrier;
  private readonly connectedAt = new Map<string, number>();
  private readonly resync = new Map<string, { snapshot_ms: number; ready_ms: number }>();
  private readonly checkpointAt = new Map<L2Symbol, number>();
  private readonly sessions: Map<L2Symbol, L2LiveCanarySession>;
  private readonly loopDelay = process.env.MICROSTRUCTURE_DIAGNOSTICS === "1" ? monitorEventLoopDelay({ resolution: 20 }) : null;
  private readonly eventLoopStart = performance.eventLoopUtilization();
  private gcObserver: PerformanceObserver | null = null;
  private lastGc: { at: number; duration_ms: number; kind: number } | null = null;

  constructor(readonly symbols: readonly L2Symbol[]) {
    if (this.loopDelay) {
      this.loopDelay.enable();
      this.gcObserver = new PerformanceObserver((list) => { for (const entry of list.getEntries()) this.lastGc = { at: Date.now(), duration_ms: entry.duration, kind: Number((entry as PerformanceEntry & { detail?: { kind?: number } }).detail?.kind ?? 0) }; });
      this.gcObserver.observe({ entryTypes: ["gc"] });
    }
    this.sessions = new Map(symbols.map((symbol) => [symbol, new L2LiveCanarySession({
      symbol,
      factSink: (event) => {
        this.barrier?.observe(Number(event.fact.availableTime));
        if ((!event.result.accepted || (event.result.trustBefore === "LIVE" && event.trust !== "LIVE"))
          && this.barrier?.schema === "v2-producer-barrier-v2") this.barrier.reject(Number(event.fact.availableTime));
        const { view, fullView, diagnostic, ...factEvent } = event;
        if (event.result.trustBefore !== "LIVE" && event.trust === "LIVE") this.updateBarrier();
        const trustedLatency = view ? Math.max(0, Date.now() - Number(event.fact.receivedTime)) : null;
        const recentGc = this.lastGc && Date.now() - this.lastGc.at <= 1_000 ? this.lastGc : null;
        emit({
          type: "fact", ...factEvent,
          exact_available_latency_ms: Math.max(0, Number(event.fact.availableTime) - Number(event.fact.receivedTime)),
          trusted_view_latency_ms: trustedLatency,
          diagnostic: { ...diagnostic, worker_event_loop_delay_max_ms: this.loopDelay ? Number(this.loopDelay.max) / 1e6 : null,
            worker_event_loop_utilization: performance.eventLoopUtilization(this.eventLoopStart), worker_gc_pause_ms: recentGc?.duration_ms ?? null,
            worker_gc_kind: recentGc?.kind ?? null, worker_cpu: trustedLatency !== null && trustedLatency >= 10 ? process.cpuUsage() : null }
        });
        this.loopDelay?.reset();
        const at = Number(event.fact.availableTime);
        const previous = this.checkpointAt.get(symbol);
        if (view && event.trust === "LIVE" && (previous === undefined || at - previous >= 30_000)) {
          this.checkpointAt.set(symbol, at);
          emit({ type: "checkpoint", fact: event.fact, view: fullView() });
        }
      },
      controlSink: (event) => {
        this.barrier?.observe(Number(event.at));
        if (event.control === "connect") this.connectedAt.set(symbol, event.at);
        if (event.control === "disconnect" && this.barrier?.schema === "v2-producer-barrier-v2") this.barrier.reject(event.at);
        emit({ type: "control", ...event });
      },
      rawSink: (event) => emit({ type: "raw", ...event }),
      diagnosticSink: (event) => {
        if (["NORMALIZATION_REJECTED", "WS_RECONNECT_SCHEDULED", "WS_ERROR", "SOURCE_STALL"].includes(String(event.event_type))) this.barrier?.reject();
        if (!event.log_suppressed) emit({ type: "transport_diagnostic", ...event });
      },
      incidentSink: (event) => emit({ type: "incident", ...event })
    })]));
  }

  onAttempt(event: L2CanaryConnectEvent): void { this.each(event, "onAttempt"); }
  onConnect(event: L2CanaryConnectEvent): void { this.each(event, "onConnect"); }
  onDisconnect(event: Pick<L2CanaryConnectEvent, "venue" | "cycleId">): void {
    for (const session of this.sessions.values()) session.onDisconnect(event);
  }

  onRawFrame(frame: L2CanaryRawFrame): void {
    const raw = webSocketPayloadToUtf8Text(frame.payload);
    const matched = this.symbols.filter((symbol) => raw.includes(symbol) || raw.includes(symbol === "BTCUSDT" ? "BTC-USDT-SWAP" : "ETH-USDT-SWAP"));
    for (const symbol of matched.length ? matched : this.symbols) this.sessions.get(symbol)!.onRawFrame(frame);
  }

  report(): L2LiveCanaryReport {
    return { kind: "exact-l2-live-canary-v1", venues: this.symbols.flatMap((symbol) => this.sessions.get(symbol)!.report().venues), transcript: { enabled: false, rawFrames: 0, bytes: 0, truncated: false }, replay: null };
  }

  sourceHealth() { return [...this.sessions.values()].flatMap((session) => session.sourceHealth()); }
  updateBarrier(): void {
    if (this.barrier?.schema !== "v2-producer-barrier-v2") return;
    const health = this.sourceHealth();
    for (const lane of health) if (lane.live && lane.lastLiveAt !== null && this.resync.get(lane.symbol)?.snapshot_ms !== lane.lastLiveAt)
      this.resync.set(lane.symbol, { snapshot_ms: lane.lastLiveAt, ready_ms: Math.max(Date.now(), lane.lastLiveAt) });
    if (health.length !== this.symbols.length || health.some(lane => !lane.live || lane.lastLiveAt === null)) return;
    this.barrier?.live({ lanes: Object.fromEntries(health.map(lane => [
      lane.venue === "okx" ? lane.symbol.replace("USDT", "-USDT-SWAP") : lane.symbol,
      { cycle_id: lane.currentCycleId!, connected_ms: this.connectedAt.get(lane.symbol)!, ...this.resync.get(lane.symbol)! }
    ])) });
  }
  closeDiagnostics(): void { this.loopDelay?.disable(); this.gcObserver?.disconnect(); }

  private each(event: L2CanaryConnectEvent, method: "onAttempt" | "onConnect"): void {
    for (const symbol of this.symbols) this.sessions.get(symbol)![method]({ ...event, restEndpoint: event.venue === "binance" ? `https://fapi.binance.com/fapi/v1/depth?symbol=${symbol}&limit=1000` : null });
  }
}

export async function main(argv = process.argv.slice(2)): Promise<void> {
  const venue = value(argv, "--venue") as L2Venue;
  if (!(["binance", "okx", "bybit"] as const).includes(venue)) throw new Error("--venue must be binance, okx, or bybit");
  const durationMs = positive(value(argv, "--duration-ms"), "--duration-ms");
  const maxMessages = positive(value(argv, "--max-messages", String(Number.MAX_SAFE_INTEGER)), "--max-messages");
  const symbols = parseSymbols(value(argv, "--symbols", ALL_SYMBOLS.join(",")));
  const deadline = canaryDeadline(durationMs);
  const deadlineController = new AbortController();
  const plannedStop = () => deadlineController.abort();
  if (deadline !== undefined) process.on("SIGUSR2", plannedStop);
  const controller = new AbortController();
  output = new BoundedJsonOutput(process.stdout, error => {
    process.stderr.write(`L2_OUTPUT_FAILED ${error.message}\n`);
    controller.abort();
  });
  const transport = new TwoSymbolL2Transport(symbols);
  const barrier = transport.barrier = new HourlyBarrier(`${venue}:MBP_L2`, emit);
  const barrierTimer = setInterval(() => {
    const health = transport.sourceHealth();
    transport.updateBarrier();
    barrier.publish(Date.now(), health.length === symbols.length && health.every(lane => lane.live), health);
  }, 250);
  const stop = () => controller.abort();
  const onMessage = (message: unknown) => { if (typeof message === "object" && message !== null && "type" in message && message.type === "capture_abort") stop(); };
  process.on("message", onMessage);
  process.once("SIGTERM", stop);
  process.once("SIGINT", stop);
  try {
    emit({ type: "worker_started", venue, symbols, pid: process.pid, requested_duration_ms: durationMs, started_at: new Date().toISOString() });
    const smoke = await runWsLiveSmoke({
      venues: [venue as WsLiveSmokeVenue], symbols: symbols.map((symbol) => symbol.slice(0, 3)), marketType: "perp", booksOnly: true,
      l2Canary: transport, operationalSession: true, maxRuntimeMs: durationMs,
      captureDeadlineMs: deadline, deadlineSignal: deadlineController.signal, maxMessages, signal: controller.signal,
      diagnosticSink: (event) => {
        if (["NORMALIZATION_REJECTED", "WS_RECONNECT_SCHEDULED", "WS_ERROR", "SOURCE_STALL"].includes(String(event.event_type))) barrier.reject();
        if (!event.log_suppressed) emit({ type: "transport_diagnostic", ...event });
      }
    });
    if (output.failure) throw output.failure;
    const expectedStop = smoke.stopReason === "max_runtime_reached" || smoke.stopReason === "user_interrupt";
    if (!expectedStop || (smoke.sourceLiveAtStop ?? []).length !== symbols.length) barrier.reject();
    barrier.publish(Date.parse(smoke.finishedAt), true, { source_live_at_stop: smoke.sourceLiveAtStop, reason: smoke.stopReason }, true);
    emit({ type: "worker_complete", venue, smoke, l2: transport.report(), requested_duration_ms: durationMs,
      capture_deadline_ms: deadline, started_at: smoke.startedAt, completed_at: smoke.finishedAt, elapsed_ms: smoke.durationMs,
      completion_reason: smoke.stopReason, expected_stop: expectedStop, stopReason: smoke.stopReason,
      source_live_at_stop: (smoke.sourceLiveAtStop ?? []).map((lane) => lane.split(":")[1]) });
    if (!expectedStop || (smoke.stopReason !== "user_interrupt" && (deadline === undefined ? smoke.durationMs < durationMs : Date.parse(smoke.finishedAt) < deadline))) process.exitCode = 1;
  } finally {
    clearInterval(barrierTimer);
    transport.closeDiagnostics();
    process.off("SIGTERM", stop);
    process.off("SIGINT", stop);
    process.off("message", onMessage);
    if (process.connected) process.disconnect();
    try { await output.flush(); } finally { process.off("SIGUSR2", plannedStop); }
  }
}

function emit(value: unknown): void {
  if (!output) throw new Error("L2_OUTPUT_NOT_INITIALIZED");
  output.write(value);
}

function value(args: readonly string[], name: string, fallback?: string): string {
  const index = args.indexOf(name);
  const result = index < 0 ? fallback : args[index + 1];
  if (!result) throw new Error(`missing ${name}`);
  return result;
}

function positive(raw: string, name: string): number {
  const result = Number(raw);
  if (!Number.isSafeInteger(result) || result < 1) throw new Error(`${name} must be a positive integer`);
  return result;
}

function parseSymbols(raw: string): L2Symbol[] {
  const symbols = [...new Set(raw.split(",").map((value) => value.trim().toUpperCase()))];
  if (!symbols.length || symbols.some((symbol) => !ALL_SYMBOLS.includes(symbol as L2Symbol))) throw new Error("--symbols must contain BTCUSDT and/or ETHUSDT");
  return symbols as L2Symbol[];
}

if (process.argv[1] && import.meta.url === pathToFileURL(path.resolve(process.argv[1])).href) {
  void main().catch(async (error) => {
    const message = error instanceof Error ? error.message : String(error);
    process.stderr.write(`L2_WORKER_FATAL ${message}\n`);
    try { emit({ type: "worker_fatal", error: message }); await output?.flush(); } catch { /* original failure retained on stderr */ }
    process.exitCode = 1;
  });
}

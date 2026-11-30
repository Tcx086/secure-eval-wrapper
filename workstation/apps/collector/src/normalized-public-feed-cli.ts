import { canaryDeadline } from "./canary-deadline";
import { startNormalizedPublicFeed, type NormalizedPublicTradeV1 } from "./ws/normalized-public-feed";
import { DEFAULT_WS_LIVE_SMOKE_VENUES, type WsLiveSmokeVenue } from "./ws/live-smoke-runner";
import { HourlyBarrier } from "./hourly-barrier";
import { BoundedJsonOutput } from "./bounded-json-output";

const args = parseArgs(process.argv.slice(2));
const deadline = canaryDeadline(args.maxRuntimeMs);
const deadlineController = new AbortController();
const plannedStop = () => deadlineController.abort();
if (deadline !== undefined) process.on("SIGUSR2", plannedStop);
let session: ReturnType<typeof startNormalizedPublicFeed> | null = null;
let live = false;
let cycle = "", connectedAt = 0;
const acknowledgements = new Map<string, number>();
const firstTrades = new Map<string, number>();
const symbols = args.symbols.map(symbol => symbol.replace(/USDT$/, ""));
const recovery = () => {
  if (!symbols.every(symbol => acknowledgements.has(symbol) && firstTrades.has(symbol))) return;
  barrier.live({ lanes: Object.fromEntries(symbols.map(symbol => [
    args.venue === "okx" ? `${symbol}-USDT-SWAP` : `${symbol}USDT`,
    { cycle_id: cycle, connected_ms: connectedAt, ready_ms: Math.max(acknowledgements.get(symbol)!, firstTrades.get(symbol)!) }
  ])) });
};
const output = new BoundedJsonOutput(process.stdout, error => {
  barrier.reject();
  process.stderr.write(`WS_SESSION_DIAG ${JSON.stringify({ event_type: "OUTPUT_FAILED", reason: error.message, timestamp_utc: new Date().toISOString() })}\n`);
  queueMicrotask(() => session?.stop());
});
const emit = (value: unknown) => {
  try { output.write(value); }
  catch (error) { if (!output.failure) throw error; } // The latched failure stops capture and forbids a PASS barrier.
};
const barrier = new HourlyBarrier(`${args.venue}:TRADE_TAPE`, emit);
const barrierTimer = setInterval(() => barrier.publish(Date.now(), live, { live }), 250);

const onEvent = (event: NormalizedPublicTradeV1) => {
  barrier.observe(Date.parse(event.available_time));
  if (barrier.schema === "v2-producer-barrier-v2") {
    const symbol = event.symbol.replace(/USDT$/, "");
    if (!firstTrades.has(symbol)) firstTrades.set(symbol, Date.parse(event.available_time));
    recovery();
  }
  emit({ type: "event", event });
};

session = startNormalizedPublicFeed({
  venue: args.venue,
  marketType: args.marketType,
  symbols: args.symbols,
  maxRuntimeMs: args.maxRuntimeMs,
  captureDeadlineMs: deadline, deadlineSignal: deadlineController.signal,
  maxMessages: args.maxMessages,
  attempt: workerAttempt(),
  diagnosticSink: (event) => {
    const kind = String(event.event_type);
    const at = Date.parse(String(event.timestamp_utc));
    if (kind === "WS_OPEN") {
      cycle = String(event.cycle_id); connectedAt = at;
      acknowledgements.clear(); firstTrades.clear();
      if (args.venue === "binance") for (const symbol of symbols) acknowledgements.set(symbol, at);
    }
    if (kind === "WS_SUBSCRIBE_ACK" && event.cycle_id === cycle && event.symbol) {
      const symbol = String(event.symbol).replace(/USDT$/, "");
      if (!acknowledgements.has(symbol)) acknowledgements.set(symbol, at);
      recovery();
    }
    if (["WS_CLOSE", "SOURCE_STALL"].includes(kind) && barrier.schema === "v2-producer-barrier-v2") barrier.reject(at);
    if (kind === "WS_SUBSCRIBE_ACK" || (kind === "WS_OPEN" && args.venue === "binance")) live = true;
    if (["NORMALIZATION_REJECTED", "WS_SUBSCRIBE_ERROR", "WS_ERROR", "WS_RECONNECT_SCHEDULED"].includes(kind)) barrier.reject(at);
    if (kind === "WS_CLOSE") live = false;
    if (!event.log_suppressed) process.stderr.write(`WS_SESSION_DIAG ${JSON.stringify(event)}\n`);
  },
  onEvent
});

const stop = () => session?.stop();
process.once("SIGINT", stop);
process.once("SIGTERM", stop);

try {
  const report = await session.done;
  clearInterval(barrierTimer);
  if (output.failure || report.session.stopReason !== "max_runtime_reached" || report.session.venues.some(venue => !venue.connected || (barrier.schema === "v2-producer-barrier-v1" && venue.connectionErrors.length > 0))) barrier.reject();
  barrier.publish(Date.parse(report.session.finishedAt), true, report.session.venues, true);
  try { await output.flush(); } catch { /* The structured failure below remains authoritative. */ }
  process.stderr.write(`${JSON.stringify({ type: "session_report", stdout_backpressure: Boolean(output.failure), output_failure: output.failure?.message ?? null, output_pressure: output.pressure, report })}\n`);
  process.exitCode = output.failure ? 3 : report.session.venues.some((venue) => venue.connectionErrors.length > 0) ? 2 : 0;
} catch (error) {
  process.stderr.write(`${JSON.stringify({ type: "session_error", message: error instanceof Error ? error.message : String(error) })}\n`);
  process.exitCode = output.failure ? 3 : 1;
} finally {
  clearInterval(barrierTimer);
  process.removeListener("SIGUSR2", plannedStop);
  process.removeListener("SIGINT", stop);
  process.removeListener("SIGTERM", stop);
}

interface ParsedArgs {
  venue: WsLiveSmokeVenue;
  marketType: "spot" | "perp";
  symbols: string[];
  maxRuntimeMs: number;
  maxMessages?: number;
}

function parseArgs(values: string[]): ParsedArgs {
  const parsed = new Map<string, string>();
  for (let index = 0; index < values.length; index += 2) {
    const key = values[index];
    const value = values[index + 1];
    if (!key?.startsWith("--") || value === undefined) throw new Error(`invalid argument at position ${index}`);
    if (parsed.has(key)) throw new Error(`duplicate argument ${key}`);
    parsed.set(key, value);
  }
  const allowed = new Set(["--venue", "--market-type", "--symbols", "--max-runtime-ms", "--max-messages"]);
  for (const key of parsed.keys()) if (!allowed.has(key)) throw new Error(`unknown argument ${key}`);
  const venue = parsed.get("--venue") as WsLiveSmokeVenue;
  if (!DEFAULT_WS_LIVE_SMOKE_VENUES.includes(venue)) throw new Error("invalid --venue");
  const marketType = parsed.get("--market-type");
  if (marketType !== "spot" && marketType !== "perp") throw new Error("invalid --market-type");
  if (venue === "hyperliquid" && marketType === "spot") throw new Error("Hyperliquid spot is outside the factual native BTC/ETH universe");
  const symbols = (parsed.get("--symbols") ?? "").split(",").map((value) => value.trim()).filter(Boolean);
  if (!symbols.length || symbols.some((value) => !["BTC", "ETH", "BTCUSDT", "ETHUSDT"].includes(value.toUpperCase()))) throw new Error("invalid --symbols");
  const maxRuntimeMs = Number(parsed.get("--max-runtime-ms"));
  if (!Number.isInteger(maxRuntimeMs) || maxRuntimeMs <= 0 || maxRuntimeMs > 86_400_000) throw new Error("invalid --max-runtime-ms");
  const rawMaxMessages = parsed.get("--max-messages");
  const maxMessages = rawMaxMessages === undefined ? undefined : Number(rawMaxMessages);
  if (maxMessages !== undefined && (!Number.isSafeInteger(maxMessages) || maxMessages <= 0)) throw new Error("invalid --max-messages");
  return { venue, marketType, symbols: symbols.map((value) => value.toUpperCase()), maxRuntimeMs, maxMessages };
}

function workerAttempt(): number {
  const value = Number(process.env.WS_WORKER_ATTEMPT ?? "1");
  return Number.isSafeInteger(value) && value > 0 ? value : 1;
}

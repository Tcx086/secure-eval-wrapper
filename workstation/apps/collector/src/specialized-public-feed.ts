import { createDefaultWebSocket } from "./ws/live-smoke-runner";
import WebSocket from "ws";
import { randomUUID } from "node:crypto";
import { ConnectionEvidence, DisconnectPatterns, redactConnectionDiagnostic } from "./ws/connection-evidence";

export class SourceFailure extends Error {
  constructor(message: string, readonly diagnostic: Record<string, unknown>, cause?: unknown) { super(message, { cause }); this.name = "SourceFailure"; }
}
export function sourceErrorDiagnostic(error: unknown): Record<string, unknown> {
  const message = error instanceof Error ? error.message : String(error);
  return { utc: new Date().toISOString(), event_type: "SOURCE_ERROR", exception_class: error instanceof Error ? error.name : "Error",
    message: message.length > 2048 ? `${message.slice(0, 2048)}[TRUNCATED]` : message,
    ...(error instanceof SourceFailure ? error.diagnostic : { classification: "SOURCE_PROCESSING_ERROR" }) };
}

export type SourceFamily = "option_trade" | "option_instrument" | "option_state" | "market_state";

export interface SourceFactV2 {
  schema_version: "workstation-source-fact-v2";
  source_family: SourceFamily;
  venue: "deribit" | "hyperliquid";
  symbol: "BTC" | "ETH";
  instrument_id: string;
  source: "websocket" | "rest";
  source_channel: string;
  source_event_key: string;
  received_time: string;
  available_time: string;
  snapshot_id?: string;
  native_event_time?: string;
  underlying?: string;
  expiry_time?: string;
  strike?: number;
  option_type?: "call" | "put";
  price?: number;
  amount?: number;
  direction?: "buy" | "sell";
  trade_id?: string;
  trade_sequence?: number;
  creation_time?: string;
  active?: boolean;
  instrument_state?: string;
  settlement_period?: string;
  settlement_currency?: string;
  open_interest?: number;
  mark_iv?: number;
  mark_price?: number;
  underlying_price?: number;
  underlying_index?: string;
  funding?: number;
  premium?: number | null;
  oracle_price?: number;
  mark_oracle_spread?: number;
}

type JsonRecord = Record<string, unknown>;
type FetchLike = typeof fetch;
export const DERIBIT_OPTION_TRADE_CHANNELS = ["trades.option.BTC.100ms", "trades.option.ETH.100ms"] as const;
export const DERIBIT_OPTION_CHANNELS = [...DERIBIT_OPTION_TRADE_CHANNELS, "instrument.state.option.BTC", "instrument.state.option.ETH"] as const;

export interface SchedulerOptions {
  intervalMs: number;
  signal: AbortSignal;
  task: (scheduledBoundary: string) => Promise<void>;
  onError?: (error: unknown) => void;
  onDiagnostic?: (event: Record<string, unknown>) => void;
  now?: () => number;
  wait?: (ms: number, signal: AbortSignal) => Promise<void>;
  maxRuns?: number;
}

export async function runCadencedPoll(options: SchedulerOptions): Promise<void> {
  if (!Number.isSafeInteger(options.intervalMs) || options.intervalMs <= 0) throw new Error("interval must be a positive integer");
  const now = options.now ?? Date.now;
  const wait = options.wait ?? abortableDelay;
  let boundary = now();
  let runs = 0;
  while (!options.signal.aborted && (options.maxRuns === undefined || runs < options.maxRuns)) {
    const cycle = new Date(boundary).toISOString();
    try { await options.task(cycle); options.onDiagnostic?.({ utc: new Date(now()).toISOString(), event_type: "POLL_COMPLETE", cycle_id: cycle, retry_attempt: runs, result: "COMPLETED" }); }
    catch (error) { options.onError?.(new SourceFailure(error instanceof Error ? error.message : String(error), { ...sourceErrorDiagnostic(error), cycle_id: cycle, retry_attempt: runs, retry_result: "FAILED" }, error)); }
    runs += 1;
    boundary += options.intervalMs;
    while (boundary <= now()) boundary += options.intervalMs;
    if (!options.signal.aborted && (options.maxRuns === undefined || runs < options.maxRuns)) await wait(Math.max(0, boundary - now()), options.signal);
  }
}

export function parseDeribitOptionTrade(value: unknown, receivedTime: string, availableTime: string, channel: string): SourceFactV2 {
  const trade = record(value, "Deribit option trade");
  const instrument = text(trade.instrument_name, "instrument_name");
  const contract = parseOptionInstrumentName(instrument);
  const tradeId = text(trade.trade_id, "trade_id");
  const direction = trade.direction;
  if (direction !== "buy" && direction !== "sell") throw new Error("invalid Deribit option direction");
  return causal({
    schema_version: "workstation-source-fact-v2",
    source_family: "option_trade",
    venue: "deribit",
    symbol: contract.underlying,
    instrument_id: instrument,
    source: "websocket",
    source_channel: channel,
    source_event_key: tradeId,
    received_time: receivedTime,
    available_time: availableTime,
    native_event_time: isoMilliseconds(trade.timestamp, "timestamp"),
    underlying: contract.underlying,
    expiry_time: contract.expiry_time,
    strike: contract.strike,
    option_type: contract.option_type,
    price: finite(trade.price, "price"),
    amount: finite(trade.amount, "amount"),
    direction,
    trade_id: tradeId,
    ...(safeInteger(trade.trade_seq) === undefined ? {} : { trade_sequence: safeInteger(trade.trade_seq) })
  });
}

export function parseDeribitInstrument(value: unknown, receivedTime: string, availableTime: string, snapshotId: string): SourceFactV2 {
  const instrument = record(value, "Deribit option instrument");
  const name = text(instrument.instrument_name, "instrument_name");
  const contract = parseOptionInstrumentName(name);
  const optionType = instrument.option_type;
  if (optionType !== "call" && optionType !== "put") throw new Error("invalid Deribit option_type");
  return causal({
    schema_version: "workstation-source-fact-v2",
    source_family: "option_instrument",
    venue: "deribit",
    symbol: contract.underlying,
    instrument_id: name,
    source: "rest",
    source_channel: "public/get_instruments",
    source_event_key: `${snapshotId}:${name}`,
    received_time: receivedTime,
    available_time: availableTime,
    snapshot_id: snapshotId,
    underlying: text(instrument.base_currency, "base_currency"),
    expiry_time: isoMilliseconds(instrument.expiration_timestamp, "expiration_timestamp"),
    strike: finite(instrument.strike, "strike"),
    option_type: optionType,
    creation_time: isoMilliseconds(instrument.creation_timestamp, "creation_timestamp"),
    active: boolean(instrument.is_active, "is_active"),
    instrument_state: text(instrument.state, "state"),
    settlement_period: text(instrument.settlement_period, "settlement_period"),
    settlement_currency: text(instrument.settlement_currency, "settlement_currency")
  });
}

export function parseDeribitLifecycle(value: unknown, receivedTime: string, availableTime: string, channel: string): SourceFactV2 {
  const lifecycle = record(value, "Deribit option lifecycle");
  const instrument = text(lifecycle.instrument_name, "instrument_name");
  const contract = parseOptionInstrumentName(instrument);
  const state = text(lifecycle.state, "state");
  const nativeEventTime = isoMilliseconds(lifecycle.timestamp, "timestamp");
  return causal({
    schema_version: "workstation-source-fact-v2",
    source_family: "option_instrument",
    venue: "deribit",
    symbol: contract.underlying,
    instrument_id: instrument,
    source: "websocket",
    source_channel: channel,
    source_event_key: `${instrument}:${nativeEventTime}:${state}`,
    received_time: receivedTime,
    available_time: availableTime,
    native_event_time: nativeEventTime,
    underlying: contract.underlying,
    expiry_time: contract.expiry_time,
    strike: contract.strike,
    option_type: contract.option_type,
    instrument_state: state
  });
}

export function parseDeribitOptionState(value: unknown, receivedTime: string, availableTime: string, snapshotId: string, state = "open"): SourceFactV2 {
  const summary = record(value, "Deribit option state");
  const instrument = text(summary.instrument_name, "instrument_name");
  const contract = parseOptionInstrumentName(instrument);
  return causal({
    schema_version: "workstation-source-fact-v2",
    source_family: "option_state",
    venue: "deribit",
    symbol: contract.underlying,
    instrument_id: instrument,
    source: "rest",
    source_channel: "public/get_book_summary_by_currency",
    source_event_key: `${snapshotId}:${instrument}`,
    received_time: receivedTime,
    available_time: availableTime,
    snapshot_id: snapshotId,
    underlying: contract.underlying,
    expiry_time: contract.expiry_time,
    strike: contract.strike,
    option_type: contract.option_type,
    open_interest: finite(summary.open_interest, "open_interest"),
    mark_iv: finite(summary.mark_iv, "mark_iv"),
    instrument_state: state,
    mark_price: finite(summary.mark_price, "mark_price"),
    underlying_price: finite(summary.underlying_price, "underlying_price"),
    underlying_index: text(summary.underlying_index, "underlying_index")
  });
}

export function parseHyperliquidStates(value: unknown, receivedTime: string, availableTime: string, snapshotId: string): SourceFactV2[] {
  if (!Array.isArray(value) || value.length !== 2) throw new Error("invalid Hyperliquid metaAndAssetCtxs response");
  const meta = record(value[0], "Hyperliquid metadata");
  if (!Array.isArray(meta.universe) || !Array.isArray(value[1]) || meta.universe.length !== value[1].length) throw new Error("Hyperliquid universe/context mismatch");
  const output: SourceFactV2[] = [];
  for (let index = 0; index < meta.universe.length; index += 1) {
    const asset = record(meta.universe[index], "Hyperliquid asset");
    const name = asset.name;
    if (name !== "BTC" && name !== "ETH") continue;
    const context = record(value[1][index], "Hyperliquid asset context");
    const mark = finiteTextNumber(context.markPx, "markPx");
    const oracle = finiteTextNumber(context.oraclePx, "oraclePx");
    output.push(causal({
      schema_version: "workstation-source-fact-v2",
      source_family: "market_state",
      venue: "hyperliquid",
      symbol: name,
      instrument_id: name,
      source: "rest",
      source_channel: "info/metaAndAssetCtxs",
      source_event_key: `${snapshotId}:${name}`,
      received_time: receivedTime,
      available_time: availableTime,
      snapshot_id: snapshotId,
      funding: finiteTextNumber(context.funding, "funding"),
      open_interest: finiteTextNumber(context.openInterest, "openInterest"),
      premium: context.premium === null ? null : finiteTextNumber(context.premium, "premium"),
      mark_price: mark,
      oracle_price: oracle,
      mark_oracle_spread: mark - oracle
    }));
  }
  if (output.length !== 2 || new Set(output.map(f => f.symbol)).size !== 2) throw new Error("Hyperliquid response omitted or duplicated BTC or ETH");
  return output;
}

export async function pollDeribitOptions(options: { scheduledBoundary: string; emit: (fact: SourceFactV2) => void; timeoutMs: number; signal: AbortSignal; fetch?: FetchLike; now?: () => number }): Promise<void> {
  const fetcher = options.fetch ?? fetch;
  const now = options.now ?? Date.now;
  const snapshotId = `deribit-options:${options.scheduledBoundary}`;
  for (const currency of ["BTC", "ETH"] as const) {
    const instruments = await getJson(`https://www.deribit.com/api/v2/public/get_instruments?currency=${currency}&kind=option&expired=false`, options.timeoutMs, options.signal, fetcher, now);
    const values = rpcResult(instruments.body);
    if (!Array.isArray(values)) throw new Error("Deribit instruments result is not an array");
    const states = new Map<string, string>();
    for (const value of values) {
      const fact = parseDeribitInstrument(value, instruments.receivedTime, new Date(now()).toISOString(), snapshotId);
      states.set(fact.instrument_id, fact.instrument_state!);
      options.signal.throwIfAborted();
      await options.emit(fact);
    }
    const summaries = await getJson(`https://www.deribit.com/api/v2/public/get_book_summary_by_currency?currency=${currency}&kind=option`, options.timeoutMs, options.signal, fetcher, now);
    const summaryValues = rpcResult(summaries.body);
    if (!Array.isArray(summaryValues)) throw new Error("Deribit option-state result is not an array");
    for (const value of summaryValues) {
      const name = text(record(value, "Deribit option state").instrument_name, "instrument_name");
      options.signal.throwIfAborted();
      await options.emit(parseDeribitOptionState(value, summaries.receivedTime, new Date(now()).toISOString(), snapshotId, states.get(name) ?? "open"));
    }
  }
}

export async function pollHyperliquid(options: { scheduledBoundary: string; emit: (fact: SourceFactV2) => void; timeoutMs: number; signal: AbortSignal; fetch?: FetchLike; now?: () => number; fundingEvidence?: (raw: string, received: string) => Promise<void> }): Promise<void> {
  const fetcher = options.fetch ?? fetch;
  const now = options.now ?? Date.now;
  const response = await getJson("https://api.hyperliquid.xyz/info", options.timeoutMs, options.signal, fetcher, now, { method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify({ type: "metaAndAssetCtxs" }) });
  const available = new Date(now()).toISOString();
  for (const fact of parseHyperliquidStates(response.body, response.receivedTime, available, `hyperliquid-state:${options.scheduledBoundary}`)) options.emit(fact);
  await options.fundingEvidence?.(response.raw, response.receivedTime);
}

export async function runDeribitOptionTrades(options: { emit: (fact: SourceFactV2) => void; signal: AbortSignal; onError?: (error: unknown) => void; onConnected?: () => void; onDisconnected?: () => void; onDiagnostic?: (event: Record<string, unknown>) => void; sessionId?: string; now?: () => number; socketFactory?: (url: string) => WebSocket }): Promise<void> {
  const now = options.now ?? Date.now;
  const socketFactory = options.socketFactory ?? ((url) => createDefaultWebSocket(url, 8 * 1024 * 1024));
  const session = options.sessionId ?? randomUUID();
  let attempt = 0;
  let previous: string | null = null, disconnectedAt: number | null = null;
  const patterns = new DisconnectPatterns();
  while (!options.signal.aborted) {
    const connection = randomUUID();
    const context = { source: "deribit", capability: "SHARED_OPTION_EVENT_CHANNELS", products: ["BTC", "ETH"],
      session_id: session, shared_session_id: session, connection_id: connection, channels: DERIBIT_OPTION_CHANNELS, reconnect_attempt: attempt++ };
    const evidence = new ConnectionEvidence(connection, now);
    const diagnostic = (event_type: string, detail: Record<string, unknown> = {}) => {
      const measured = evidence.event(event_type, detail);
      if (measured) options.onDiagnostic?.(redactConnectionDiagnostic({ utc: new Date(now()).toISOString(), ...context, event_type, ...measured }) as Record<string, unknown>);
    };
    const failed = (error: unknown, detail: Record<string, unknown> = {}) => options.onError?.(new SourceFailure(error instanceof Error ? error.message : String(error), { ...context, ...detail }, error));
    diagnostic("WS_CONNECT_ATTEMPT", { previous_connection_id: previous, reconnect_delay_ms: disconnectedAt === null ? null : now() - disconnectedAt });
    try {
      await new Promise<void>((resolve, reject) => {
        const socket = socketFactory("wss://www.deribit.com/ws/api/v2");
        socket.on("connection_timing", timing => diagnostic("WS_CONNECTION_TIMING", timing));
        const started = now();
        let acknowledged = false, lastPong = started, opened: number | null = null, firstData = false;
        let lastPing = 0;
        const terminate = (reason: string) => { diagnostic("WS_LOCAL_CLOSE_REQUEST", { reason, action: "terminate" }); socket.terminate(); };
        // Zero trades/lifecycle events are valid; an unresponsive transport is not.
        const watchdog = setInterval(() => {
          if ((!acknowledged && now()-started > 10_000) || now()-lastPong > 20_000) {
            const phase = acknowledged ? "PONG_TIMEOUT" : "SUBSCRIPTION_TIMEOUT";
            diagnostic("SOURCE_STALL", { phase });
            failed(new Error("DERIBIT_EVENT_CHANNEL_STALL"), { classification: "EVENT_CHANNEL_STALL", phase }); terminate(phase);
          } else if (socket.readyState === WebSocket.OPEN) { lastPing = now(); evidence.observe("ping"); socket.ping(); }
        }, 5000);
        socket.on("pong", () => { lastPong = now(); evidence.observe("pong"); if (acknowledged) diagnostic("WS_HEARTBEAT", { evidence: "SUBSCRIBED_SOCKET_PONG", ping_rtt_ms: lastPing ? now()-lastPing : null }); });
        const stop = () => { diagnostic("WS_LOCAL_CLOSE_REQUEST", { reason: "shutdown", action: "close" }); socket.close(1000, "shutdown"); };
        options.signal.addEventListener("abort", stop, { once: true });
        socket.once("open", () => {
          opened = now();
          diagnostic("WS_OPEN");
          socket.send(JSON.stringify({ jsonrpc: "2.0", id: 1, method: "public/subscribe", params: { channels: DERIBIT_OPTION_CHANNELS } }));
        });
        socket.on("message", (data) => {
          evidence.observe("frame");
          const received = new Date(now()).toISOString();
          try {
            const message = JSON.parse(data.toString()) as JsonRecord;
            if (message.id === 1 && Array.isArray(message.result)) {
              if (JSON.stringify([...message.result].sort()) !== JSON.stringify([...DERIBIT_OPTION_CHANNELS].sort())) throw new Error("Deribit incomplete channel acknowledgement");
              if (acknowledged) throw new Error("Deribit duplicate channel acknowledgement");
              acknowledged = true;
              diagnostic("WS_SUBSCRIBE_ACK", { reconnect_result: "ACKNOWLEDGED", acknowledged_channels: DERIBIT_OPTION_CHANNELS, subscription_recovery_ms: now()-started });
              options.onConnected?.(); return;
            }
            if (message.id === 1 && message.error !== undefined) { failed(new Error(`Deribit subscription error ${JSON.stringify(message.error).slice(0, 256)}`), { classification: "SUBSCRIPTION_ERROR" }); return; }
            const params = recordOrNull(message.params);
            if (!params || typeof params.channel !== "string") return;
            if (!acknowledged || !(DERIBIT_OPTION_CHANNELS as readonly string[]).includes(params.channel)) throw new Error("Deribit unexpected subscription channel");
            const valid = () => { evidence.observe("market"); if (!firstData) { firstData = true; diagnostic("WS_FIRST_FACT"); } };
            if (params.channel.startsWith("instrument.state.option.")) { options.emit(parseDeribitLifecycle(params.data, received, new Date(now()).toISOString(), params.channel)); valid(); return; }
            if (!Array.isArray(params.data)) return;
            for (const trade of params.data) { options.emit(parseDeribitOptionTrade(trade, received, new Date(now()).toISOString(), params.channel)); valid(); }
          } catch (error) { failed(error, { classification: "NORMALIZATION_ERROR" }); }
        });
        socket.once("error", error => {
          diagnostic("WS_ERROR", { error_code: (error as NodeJS.ErrnoException).code ?? null, error_message: error.message });
          failed(error, { classification: "CONNECTION_ERROR" });
          // Resolve on close so the replacement cannot overtake its predecessor.
          terminate("transport_error");
        });
        socket.once("close", (code, reason) => {
          clearInterval(watchdog); options.signal.removeEventListener("abort", stop);
          const detail = { close_code: code ?? null, close_reason: String(reason ?? "").slice(0, 2048), classification: "EVENT_CHANNEL_DISCONNECTED" };
          diagnostic("WS_CLOSE", { ...detail, pattern: patterns.observe(opened === null ? null : Math.max(0, now()-opened)) });
          if (!options.signal.aborted) { failed(new Error("DERIBIT_EVENT_CHANNEL_DISCONNECTED"), detail); options.onDisconnected?.(); }
          previous = connection; disconnectedAt = now(); resolve();
        });
      });
    } catch (error) { if (!options.signal.aborted) {
      diagnostic("WS_ERROR", { error_code: (error as NodeJS.ErrnoException).code ?? null, error_message: error instanceof Error ? error.message : String(error) });
      failed(error, { classification: "CONNECTION_ERROR" });
    } }
    if (!options.signal.aborted) { diagnostic("WS_RECONNECT_SCHEDULED", { backoff_delay_ms: 1000 }); await abortableDelay(1_000, options.signal); }
  }
}

function parseOptionInstrumentName(value: string): { underlying: "BTC" | "ETH"; expiry_time: string; strike: number; option_type: "call" | "put" } {
  const match = /^(BTC|ETH)-(\d{1,2})([A-Z]{3})(\d{2})-([0-9.]+)-(C|P)$/u.exec(value);
  if (!match) throw new Error("invalid Deribit option instrument name");
  const months: Record<string, number> = { JAN: 0, FEB: 1, MAR: 2, APR: 3, MAY: 4, JUN: 5, JUL: 6, AUG: 7, SEP: 8, OCT: 9, NOV: 10, DEC: 11 };
  const month = months[match[3]!];
  if (month === undefined) throw new Error("invalid Deribit option expiry month");
  return { underlying: match[1] as "BTC" | "ETH", expiry_time: new Date(Date.UTC(2000 + Number(match[4]), month, Number(match[2]), 8)).toISOString(), strike: Number(match[5]), option_type: match[6] === "C" ? "call" : "put" };
}

async function getJson(url: string, timeoutMs: number, signal: AbortSignal, fetcher: FetchLike, now: () => number, init: RequestInit = {}): Promise<{ body: unknown; raw: string; receivedTime: string }> {
  const timeout = AbortSignal.timeout(timeoutMs);
  const combined = AbortSignal.any([signal, timeout]);
  const endpoint = new URL(url);
  const request_id = randomUUID();
  let status: number | null = null;
  try {
    const response = await fetcher(url, { ...init, signal: combined });
    status = response.status;
    if (!response.ok) throw new Error(`HTTP ${response.status} from ${endpoint.host}`);
    const body = await response.text();
    const receivedTime = new Date(now()).toISOString();
    return { body: JSON.parse(body) as unknown, raw: body, receivedTime };
  } catch (error) {
    throw new SourceFailure(error instanceof Error ? error.message : String(error), { request_id,
      endpoint: `${endpoint.host}${endpoint.pathname}`, symbol: endpoint.searchParams.get("currency") ?? "BTC,ETH",
      http_status: status, timeout_ms: timeoutMs, classification: timeout.aborted ? "REQUEST_TIMEOUT" : signal.aborted ? "REQUEST_ABORTED" : status !== null && status >= 400 ? "HTTP_ERROR" : "REQUEST_ERROR",
      exception_class: error instanceof Error ? error.name : "Error" }, error);
  }
}

function rpcResult(value: unknown): unknown {
  const document = record(value, "Deribit JSON-RPC response");
  if (document.error !== undefined) throw new Error(`Deribit JSON-RPC error ${JSON.stringify(document.error).slice(0, 256)}`);
  return document.result;
}

function causal<T extends SourceFactV2>(fact: T): T {
  if (!Number.isFinite(Date.parse(fact.received_time)) || Date.parse(fact.available_time) < Date.parse(fact.received_time)) throw new Error("available_time precedes received_time");
  return fact;
}

function record(value: unknown, field: string): JsonRecord {
  const output = recordOrNull(value);
  if (!output) throw new Error(`${field} must be an object`);
  return output;
}
function recordOrNull(value: unknown): JsonRecord | null { return value !== null && typeof value === "object" && !Array.isArray(value) ? value as JsonRecord : null; }
function text(value: unknown, field: string): string { if (typeof value !== "string" || !value.trim()) throw new Error(`${field} must be text`); return value; }
function finite(value: unknown, field: string): number { if (typeof value !== "number" || !Number.isFinite(value)) throw new Error(`${field} must be finite`); return value; }
function finiteTextNumber(value: unknown, field: string): number { const output = typeof value === "string" ? Number(value) : value; if (typeof output !== "number" || !Number.isFinite(output)) throw new Error(`${field} must be numeric`); return output; }
function boolean(value: unknown, field: string): boolean { if (typeof value !== "boolean") throw new Error(`${field} must be boolean`); return value; }
function safeInteger(value: unknown): number | undefined { return typeof value === "number" && Number.isSafeInteger(value) && value >= 0 ? value : undefined; }
function isoMilliseconds(value: unknown, field: string): string { if (typeof value !== "number" || !Number.isFinite(value)) throw new Error(`${field} must be epoch milliseconds`); return new Date(value).toISOString(); }
function abortableDelay(ms: number, signal: AbortSignal): Promise<void> { return new Promise((resolve) => {
  const done = () => { clearTimeout(timer); signal.removeEventListener("abort", done); resolve(); };
  const timer = setTimeout(done, ms); signal.addEventListener("abort", done, { once: true }); if (signal.aborted) done();
}); }

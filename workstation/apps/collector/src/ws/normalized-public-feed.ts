import type { NormalizedTradeEvent } from "@oml/shared";
import { normalizeDeribitTrades } from "./deribit-normalizer";
import {
  runWsLiveSmoke,
  type AvailableNormalizedTrade,
  type WebSocketFactory,
  type WsLiveSmokeReport,
  type WsLiveSmokeVenue,
  type WsSessionDiagnosticSink
} from "./live-smoke-runner";

export const NORMALIZED_PUBLIC_TRADE_SCHEMA_VERSION = "workstation-normalized-public-trade-v1" as const;
export const MAX_DERIBIT_RECOVERY_BUFFERED_FACTS = 10_000;
const MAX_DERIBIT_RECOVERY_PAGES = 10;
const MAX_DERIBIT_RECOVERABLE_SEQUENCES = 10_000;
const DERIBIT_RECOVERY_DEADLINE_MS = 10_000;
const DERIBIT_RECOVERY_CHANNEL = "public/get_last_trades_by_instrument";

export interface NormalizedPublicTradeV1 {
  schema_version: typeof NORMALIZED_PUBLIC_TRADE_SCHEMA_VERSION;
  venue: WsLiveSmokeVenue;
  market_type: "spot" | "perp";
  symbol: string;
  instrument_id: string;
  source: "websocket" | "rest";
  source_channel: string;
  source_event_key: string;
  source_sequence?: number;
  exchange_event_time: string;
  received_time: string;
  available_time: string;
  timing_provenance: "OBSERVED_LIVE";
  side: "buy" | "sell";
  price: number;
  size: number;
}

export interface NormalizedPublicFeedOptions {
  venue: WsLiveSmokeVenue;
  marketType?: "spot" | "perp";
  symbols: readonly string[];
  onEvent: (event: NormalizedPublicTradeV1) => void;
  maxRuntimeMs?: number;
  captureDeadlineMs?: number;
  deadlineSignal?: AbortSignal;
  maxMessages?: number;
  socketFactory?: WebSocketFactory;
  now?: () => number;
  closeGraceMs?: number;
  attempt?: number;
  diagnosticSink?: WsSessionDiagnosticSink;
  sequenceBaselines?: Readonly<Record<string, number>>;
}

export interface NormalizedPublicFeedReport {
  session: WsLiveSmokeReport;
  emitted_events: number;
  blocked_missing_source_identity: number;
  rejected_invalid_event: number;
  emitted_events_by_instrument: Record<string, number>;
  raw_payload_persistence: false;
  private_apis: false;
}

export interface NormalizedPublicFeedSession {
  done: Promise<NormalizedPublicFeedReport>;
  stop(): void;
}

export function startNormalizedPublicFeed(options: NormalizedPublicFeedOptions): NormalizedPublicFeedSession {
  if (!options.symbols.length) throw new Error("symbols must not be empty");
  const controller = new AbortController();
  let emittedEvents = 0;
  let blockedMissingSourceIdentity = 0;
  let rejectedInvalidEvent = 0;
  const emittedEventsByInstrument = new Map<string, number>();
  const marketType = options.marketType ?? "perp";
  const now = options.now ?? Date.now;
  const recoveryGates = new Map<string, DeribitRecoveryGate>();
  const pendingRecoveries = new Set<Promise<void>>();
  const sequenceBaselines = options.sequenceBaselines ?? parseDeribitSequenceBaselines(
    process.env.DERIBIT_SEQUENCE_BASELINES, options.venue, options.attempt ?? 1, options.symbols
  );
  if (options.venue === "deribit" && (options.attempt ?? 1) > 1) {
    for (const [symbol, baseline] of Object.entries(sequenceBaselines ?? {})) {
      if (Number.isSafeInteger(baseline) && baseline >= 0) recoveryGates.set(symbol, { baseline, state: "waiting" });
    }
  }

  const emit = (record: NormalizedPublicTradeV1) => {
    options.onEvent(record);
    emittedEvents += 1;
    emittedEventsByInstrument.set(record.instrument_id, (emittedEventsByInstrument.get(record.instrument_id) ?? 0) + 1);
  };

  const releaseNative = (records: NormalizedPublicTradeV1[]) => {
    const releasedAt = new Date(now()).toISOString();
    for (const record of records) emit({ ...record, available_time: releasedAt });
  };

  const unresolved = (gate: DeribitRecoveryGate, first: NormalizedPublicTradeV1, reason: string) => {
    const diagnostic = {
      event_type: "DERIBIT_SEQUENCE_RECOVERY_UNRESOLVED",
      worker: `deribit-${marketType}`,
      lane: `deribit|${marketType}|${first.symbol}|TRADE`,
      baseline: gate.baseline,
      first_sequence: first.source_sequence,
      requested_range: [gate.baseline + 1, (first.source_sequence ?? gate.baseline + 1) - 1],
      failure_reason: reason.slice(0, 512)
    };
    if (options.diagnosticSink) options.diagnosticSink(diagnostic);
    else console.error(`WS_SESSION_DIAG ${JSON.stringify(diagnostic)}`);
  };

  const beginRecovery = (gate: DeribitRecoveryGate, first: NormalizedPublicTradeV1) => {
    const controller = new AbortController();
    const active: ActiveDeribitRecovery = { controller, buffered: [first], cancelled: false };
    gate.state = "recovering";
    gate.active = active;
    const recovery = recoverDeribitSequenceRange(first, gate.baseline + 1, first.source_sequence! - 1, controller, now)
      .then((recovered) => {
        if (active.cancelled) return;
        gate.state = "done";
        gate.active = undefined;
        const releasedAt = new Date(now()).toISOString();
        for (const record of recovered) emit({ ...record, available_time: releasedAt });
        releaseNative(active.buffered);
      })
      .catch((error: unknown) => {
        if (active.cancelled) return;
        gate.state = "done";
        gate.active = undefined;
        unresolved(gate, first, error instanceof Error ? error.message : String(error));
        releaseNative(active.buffered);
      });
    pendingRecoveries.add(recovery);
    void recovery.finally(() => pendingRecoveries.delete(recovery));
  };

  const accept = (available: AvailableNormalizedTrade) => {
    let record: NormalizedPublicTradeV1 | null = null;
    try {
      record = toNormalizedPublicTrade(available);
    } catch (error) {
      rejectedInvalidEvent += 1;
      options.diagnosticSink?.({ event_type: "NORMALIZATION_REJECTED", normalization_stage: "export", normalization_count: rejectedInvalidEvent,
        venue: options.venue, error_message: String(error).slice(0, 1000), timestamp_utc: new Date(now()).toISOString() });
      return;
    }
    if (record === null) {
      blockedMissingSourceIdentity += 1;
      return;
    }
    const gate = recoveryGates.get(record.symbol);
    if (!gate || gate.state === "done") { emit(record); return; }
    if (gate.state === "recovering") {
      const active = gate.active!;
      if (active.buffered.length >= MAX_DERIBIT_RECOVERY_BUFFERED_FACTS) {
        active.cancelled = true;
        active.controller.abort();
        gate.state = "done";
        gate.active = undefined;
        unresolved(gate, active.buffered[0]!, "recovery buffer bound exceeded");
        releaseNative(active.buffered);
        releaseNative([record]);
      } else active.buffered.push(record);
      return;
    }
    gate.state = "done";
    if (record.source_sequence === undefined || record.source_sequence <= gate.baseline + 1) { emit(record); return; }
    beginRecovery(gate, record);
  };

  const done = runWsLiveSmoke({
    venues: [options.venue],
    symbols: options.symbols,
    marketType,
    maxRuntimeMs: options.maxRuntimeMs,
    captureDeadlineMs: options.captureDeadlineMs,
    deadlineSignal: options.deadlineSignal,
    maxMessages: options.maxMessages,
    socketFactory: options.socketFactory,
    signal: controller.signal,
    now,
    closeGraceMs: options.closeGraceMs,
    normalizedTradeSink: accept,
    operationalSession: true,
    tradeOnly: true,
    attempt: options.attempt,
    diagnosticSink: options.diagnosticSink
  }).then(async (session) => {
    await Promise.all(pendingRecoveries);
    return {
      session,
      emitted_events: emittedEvents,
      blocked_missing_source_identity: blockedMissingSourceIdentity,
      rejected_invalid_event: rejectedInvalidEvent,
      emitted_events_by_instrument: Object.fromEntries([...emittedEventsByInstrument.entries()].sort(([left], [right]) => left.localeCompare(right))),
      raw_payload_persistence: false as const,
      private_apis: false as const
    };
  });

  return { done, stop: () => {
    controller.abort();
    for (const gate of recoveryGates.values()) gate.active?.controller.abort();
  } };
}

interface ActiveDeribitRecovery {
  controller: AbortController;
  buffered: NormalizedPublicTradeV1[];
  cancelled: boolean;
}

interface DeribitRecoveryGate {
  baseline: number;
  state: "waiting" | "recovering" | "done";
  active?: ActiveDeribitRecovery;
}

async function recoverDeribitSequenceRange(
  first: NormalizedPublicTradeV1,
  start: number,
  end: number,
  controller: AbortController,
  now: () => number
): Promise<NormalizedPublicTradeV1[]> {
  const count = end - start + 1;
  if (count <= 0 || count > MAX_DERIBIT_RECOVERABLE_SEQUENCES) throw new Error("recovery sequence bound exceeded");
  const deadline = setTimeout(() => controller.abort(), DERIBIT_RECOVERY_DEADLINE_MS);
  const candidates: NormalizedPublicTradeV1[] = [];
  let cursor = start;
  try {
    for (let page = 0; cursor <= end; page += 1) {
      if (page >= MAX_DERIBIT_RECOVERY_PAGES) throw new Error("recovery page bound exceeded");
      const url = new URL(`https://www.deribit.com/api/v2/${DERIBIT_RECOVERY_CHANNEL}`);
      url.searchParams.set("instrument_name", first.instrument_id);
      url.searchParams.set("start_seq", String(cursor));
      url.searchParams.set("end_seq", String(end));
      url.searchParams.set("count", String(Math.min(1000, end - cursor + 1)));
      url.searchParams.set("sorting", "asc");
      const response = await fetch(url, { signal: controller.signal });
      const body = await response.text();
      const receivedAt = new Date(now()).toISOString();
      if (!response.ok) throw new Error(`recovery HTTP ${response.status}`);
      const document = JSON.parse(body) as Record<string, unknown>;
      const rpcError = asRecord(document.error);
      if (rpcError) throw new Error(Number(rpcError.code) === 10028 ? "Deribit 10028 too_many_requests" : `Deribit JSON-RPC ${String(rpcError.code ?? "error")}`);
      const result = asRecord(document.result);
      if (!result || !Array.isArray(result.trades) || typeof result.has_more !== "boolean" || result.trades.length === 0) throw new Error("incomplete Deribit recovery page");
      for (const value of result.trades) {
        const trade = asRecord(value);
        if (!trade || trade.instrument_name !== first.instrument_id) throw new Error("wrong Deribit recovery instrument");
        const sequence = trade.trade_seq;
        if (typeof sequence !== "number" || !Number.isSafeInteger(sequence) || sequence !== cursor || sequence > end) throw new Error("non-contiguous Deribit recovery sequence");
        const normalized = normalizeDeribitTrades(
          { params: { channel: `trades.${first.instrument_id}.raw`, data: [trade] } },
          { marketType: first.market_type, symbol: first.symbol, venueSymbol: first.instrument_id, rawChannel: DERIBIT_RECOVERY_CHANNEL, receivedAt, isRecovery: true }
        )[0]!;
        const candidate = toNormalizedPublicTrade({ event: normalized, availableAt: receivedAt });
        if (candidate === null) throw new Error("Deribit recovery trade lacks identity");
        candidates.push({ ...candidate, source: "rest", source_channel: DERIBIT_RECOVERY_CHANNEL });
        cursor += 1;
      }
      if (cursor <= end && result.has_more !== true) throw new Error("Deribit recovery has_more inconsistency");
    }
    if (candidates.length !== count || candidates[0]?.source_sequence !== start || candidates.at(-1)?.source_sequence !== end) throw new Error("incomplete Deribit recovery range");
    return candidates;
  } finally {
    clearTimeout(deadline);
  }
}

function asRecord(value: unknown): Record<string, unknown> | null {
  return typeof value === "object" && value !== null && !Array.isArray(value) ? value as Record<string, unknown> : null;
}

export function parseDeribitSequenceBaselines(
  raw: string | undefined,
  venue: WsLiveSmokeVenue,
  attempt: number,
  symbols: readonly string[]
): Record<string, number> | undefined {
  if (venue !== "deribit" || !Number.isSafeInteger(attempt) || attempt <= 1 || !raw) return undefined;
  try {
    const value = JSON.parse(raw) as unknown;
    const record = asRecord(value);
    if (!record) return undefined;
    const entries = Object.entries(record);
    if (!entries.length || entries.some(([symbol, sequence]) =>
      !symbols.includes(symbol) || !Number.isSafeInteger(sequence) || (sequence as number) < 0
    )) return undefined;
    return Object.fromEntries(entries) as Record<string, number>;
  } catch { return undefined; }
}

export function toNormalizedPublicTrade({ event, availableAt }: AvailableNormalizedTrade): NormalizedPublicTradeV1 | null {
  if (event.tradeId === null || event.tradeId.trim() === "") return null;
  const sourceChannel = requireText(event.rawChannel, "source_channel");
  const exchangeMs = Date.parse(event.timestamp);
  const receivedMs = Date.parse(event.receivedAt);
  const availableMs = Date.parse(availableAt);
  if (![exchangeMs, receivedMs, availableMs].every(Number.isFinite)) throw new Error("normalized event contains an invalid timestamp");
  if (availableMs < receivedMs) throw new Error("available_time precedes received_time");
  if (!Number.isFinite(event.price) || event.price <= 0 || !Number.isFinite(event.size) || event.size <= 0) {
    throw new Error("normalized event contains an invalid price or size");
  }
  const sourceSequence = truthfulIntegerSequence(event);
  return {
    schema_version: NORMALIZED_PUBLIC_TRADE_SCHEMA_VERSION,
    venue: event.exchange as WsLiveSmokeVenue,
    market_type: requirePublicMarketType(event.marketType),
    symbol: event.symbol,
    instrument_id: event.venueSymbol,
    source: "websocket",
    source_channel: sourceChannel,
    source_event_key: event.tradeId,
    ...(sourceSequence === undefined ? {} : { source_sequence: sourceSequence }),
    exchange_event_time: event.timestamp,
    received_time: event.receivedAt,
    available_time: availableAt,
    timing_provenance: "OBSERVED_LIVE",
    side: event.side,
    price: event.price,
    size: event.size
  };
}

function truthfulIntegerSequence(event: NormalizedTradeEvent): number | undefined {
  // These adapters put a trade ID in `sequence`; that is identity, not a source sequence.
  if (["binance", "okx", "bybit"].includes(event.exchange)) return undefined;
  if (event.sequence === null) return undefined;
  const value = typeof event.sequence === "number" ? event.sequence : Number(event.sequence);
  return Number.isSafeInteger(value) && value >= 0 ? value : undefined;
}

function requireText(value: unknown, field: string): string {
  if (typeof value !== "string" || value.trim() === "") throw new Error(`${field} must be non-empty text`);
  return value.trim();
}

function requirePublicMarketType(value: unknown): "spot" | "perp" {
  if (value !== "spot" && value !== "perp") throw new Error("market_type must be spot or perp");
  return value;
}

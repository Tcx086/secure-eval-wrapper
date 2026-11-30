import type { ApiSource } from "@oml/contracts";
import type {
  ExchangeName,
  MarketType,
  NormalizedBookEvent,
  NormalizedTradeEvent,
  OrderBookQualitySnapshot,
  VenueDataQualitySnapshot,
  VenueFieldName,
  WsSubscriptionSpec
} from "@oml/shared";
import { buildVenueDataQualitySnapshot } from "./data-quality";
import { LocalOrderBookBuilder, type OrderBookBuilderOptions } from "./order-book-builder";

type SubscriptionCountInput = number | readonly WsSubscriptionSpec[];

export interface ReplayQualityCounts {
  bookEvents: number;
  tradeEvents: number;
  rejectedEvents: number;
  sequenceGaps: number;
  crossedBooks: number;
  staleSnapshots: number;
  recoveryEvents: number;
}

export interface ReplayBookEventsOptions extends OrderBookBuilderOptions {}

export interface ReplayBookEventResult {
  perEventQuality: OrderBookQualitySnapshot[];
  finalBookQuality: OrderBookQualitySnapshot[];
  counts: ReplayQualityCounts;
}

export interface ReplayVenueEventsInput extends OrderBookBuilderOptions {
  exchange?: ExchangeName;
  marketType?: MarketType;
  symbols?: readonly string[];
  source?: ApiSource;
  bookEvents?: readonly NormalizedBookEvent[];
  tradeEvents?: readonly NormalizedTradeEvent[];
  connectionState?: VenueDataQualitySnapshot["connectionState"];
  activeSubscriptions?: SubscriptionCountInput;
  expectedSubscriptions?: SubscriptionCountInput;
  lastHeartbeatAt?: string | null;
  heartbeatTimeoutMs?: number;
  rateLimited?: boolean;
  missingFields?: readonly VenueFieldName[];
  warnings?: readonly string[];
  notes?: readonly string[];
  timestamp?: string;
}

export interface ReplayVenueQualityResult {
  bookReplay: ReplayBookEventResult;
  venueQuality: VenueDataQualitySnapshot;
  latestTradeAt: string | null;
  counts: ReplayQualityCounts;
}

export function replayBookEvents(events: readonly NormalizedBookEvent[], options: ReplayBookEventsOptions = {}): ReplayBookEventResult {
  const replayOptions = { ...options, nowMs: options.nowMs ?? deriveBookReplayNowMs(events) };
  const builder = new LocalOrderBookBuilder(replayOptions);
  const perEventQuality: OrderBookQualitySnapshot[] = [];
  const counts = emptyCounts();

  for (const event of events) {
    counts.bookEvents += 1;
    try {
      const quality = builder.apply(event, replayOptions);
      perEventQuality.push(quality);
      countBookQuality(counts, event, quality);
    } catch {
      counts.rejectedEvents += 1;
    }
  }

  return {
    perEventQuality,
    finalBookQuality: builder.snapshots(replayOptions),
    counts
  };
}

export function replayVenueEvents(input: ReplayVenueEventsInput): ReplayVenueQualityResult {
  const bookEvents = [...(input.bookEvents ?? [])];
  const tradeEvents = [...(input.tradeEvents ?? [])];
  const nowMs = input.nowMs ?? deriveVenueReplayNowMs(bookEvents, tradeEvents);
  const replayOptions = { ...input, nowMs };
  const bookReplay = replayBookEvents(bookEvents, replayOptions);
  const counts = { ...bookReplay.counts };
  const validTradeEvents: NormalizedTradeEvent[] = [];

  for (const trade of tradeEvents) {
    counts.tradeEvents += 1;
    if (isValidTradeEvent(trade)) {
      validTradeEvents.push(trade);
    } else {
      counts.rejectedEvents += 1;
    }
  }

  const exchange = input.exchange ?? inferExchange(bookEvents, tradeEvents);
  const marketType = input.marketType ?? inferMarketType(bookEvents, tradeEvents);
  const symbols = input.symbols ? [...input.symbols] : inferSymbols(bookEvents, tradeEvents);
  const latestTradeAt = latestTimestamp(validTradeEvents.map((trade) => trade.timestamp));
  const fallbackExpectedSubscriptions = Math.max(symbols.length, bookEvents.length > 0 || tradeEvents.length > 0 ? 1 : 0);
  const expectedSubscriptions = input.expectedSubscriptions ?? input.activeSubscriptions ?? fallbackExpectedSubscriptions;
  const activeSubscriptions = input.activeSubscriptions ?? expectedSubscriptions;
  const notes = [
    "Synthetic offline replay; no live WebSocket connection was opened.",
    ...(exchange === "hyperliquid" ? ["Hyperliquid replay uses snapshot-like l2Book events, so gap detection is weaker than Binance sequence checks."] : []),
    ...(input.notes ?? [])
  ];

  const venueQuality = buildVenueDataQualitySnapshot({
    exchange,
    marketType,
    symbols,
    timestamp: input.timestamp,
    source: input.source ?? "mock",
    connectionState: input.connectionState ?? "open",
    activeSubscriptions,
    expectedSubscriptions,
    lastHeartbeatAt: input.lastHeartbeatAt ?? null,
    heartbeatTimeoutMs: input.heartbeatTimeoutMs,
    latestTradeAt,
    rateLimited: input.rateLimited ?? false,
    missingFields: input.missingFields ?? [],
    bookQuality: bookReplay.finalBookQuality,
    warnings: input.warnings ?? [],
    notes,
    nowMs
  });

  return {
    bookReplay,
    venueQuality,
    latestTradeAt,
    counts
  };
}

function emptyCounts(): ReplayQualityCounts {
  return {
    bookEvents: 0,
    tradeEvents: 0,
    rejectedEvents: 0,
    sequenceGaps: 0,
    crossedBooks: 0,
    staleSnapshots: 0,
    recoveryEvents: 0
  };
}

function countBookQuality(counts: ReplayQualityCounts, event: NormalizedBookEvent, quality: OrderBookQualitySnapshot) {
  if (quality.sequenceGap) counts.sequenceGaps += 1;
  if (quality.crossedBook) counts.crossedBooks += 1;
  if (quality.status === "stale" || quality.reasonCodes.includes("stale_book")) counts.staleSnapshots += 1;
  if (event.isRecovery || quality.sequenceGap || quality.status === "recovering") counts.recoveryEvents += 1;
}

function isValidTradeEvent(event: NormalizedTradeEvent) {
  return (
    (event.side === "buy" || event.side === "sell") &&
    Number.isFinite(event.price) &&
    event.price > 0 &&
    Number.isFinite(event.size) &&
    event.size > 0 &&
    Number.isFinite(Date.parse(event.timestamp))
  );
}

function inferExchange(bookEvents: readonly NormalizedBookEvent[], tradeEvents: readonly NormalizedTradeEvent[]): ExchangeName {
  const exchange = bookEvents[0]?.exchange ?? tradeEvents[0]?.exchange;
  if (!exchange) {
    throw new Error("Replay venue exchange is required when no events are provided");
  }
  return exchange;
}

function inferMarketType(bookEvents: readonly NormalizedBookEvent[], tradeEvents: readonly NormalizedTradeEvent[]): MarketType {
  const marketType = bookEvents[0]?.marketType ?? tradeEvents[0]?.marketType;
  if (!marketType) {
    throw new Error("Replay venue marketType is required when no events are provided");
  }
  return marketType;
}

function inferSymbols(bookEvents: readonly NormalizedBookEvent[], tradeEvents: readonly NormalizedTradeEvent[]) {
  return [...new Set([...bookEvents.map((event) => event.symbol), ...tradeEvents.map((event) => event.symbol)])];
}

function deriveBookReplayNowMs(events: readonly NormalizedBookEvent[]) {
  return timestampToMs(latestTimestamp(events.flatMap((event) => [event.receivedAt, event.timestamp]))) ?? 0;
}

function deriveVenueReplayNowMs(bookEvents: readonly NormalizedBookEvent[], tradeEvents: readonly NormalizedTradeEvent[]) {
  return (
    timestampToMs(latestTimestamp([...bookEvents.flatMap((event) => [event.receivedAt, event.timestamp]), ...tradeEvents.flatMap((event) => [event.receivedAt, event.timestamp])])) ?? 0
  );
}

function latestTimestamp(timestamps: readonly string[]) {
  const latest = timestamps
    .filter((timestamp) => Number.isFinite(Date.parse(timestamp)))
    .sort((left, right) => Date.parse(right) - Date.parse(left))[0];
  return latest ?? null;
}

function timestampToMs(timestamp: string | null) {
  if (timestamp === null) return null;
  const parsed = Date.parse(timestamp);
  return Number.isFinite(parsed) ? parsed : null;
}

import type { L2Level, MarketType, NormalizedBookEvent, NormalizedTradeEvent } from "@oml/shared";
import { finiteNumber, nonEmptyString, optionalSequence, parseTimestamp, positiveNumber } from "./normalizer-validation";
import { normalizeVenueSymbol } from "./subscription-planner";

export interface DeribitNormalizerOptions {
  marketType?: MarketType;
  symbol?: string;
  venueSymbol?: string;
  rawChannel?: string;
  receivedAt?: string;
  isBootstrap?: boolean;
  isRecovery?: boolean;
}

type RecordLike = Record<string, unknown>;

function asRecord(value: unknown, context: string): RecordLike {
  if (typeof value !== "object" || value === null || Array.isArray(value)) {
    throw new Error(`Invalid Deribit ${context} payload`);
  }
  return value as RecordLike;
}

function optionalRecord(value: unknown): RecordLike | null {
  if (typeof value !== "object" || value === null || Array.isArray(value)) return null;
  return value as RecordLike;
}

function stringOrNull(value: unknown) {
  if (typeof value === "string" || typeof value === "number") {
    return String(value);
  }
  return null;
}

function notificationData(message: RecordLike, context: string): { data: unknown; channel: string | null } {
  const params = optionalRecord(message.params);
  if (params) {
    return { data: params.data, channel: stringOrNull(params.channel) };
  }
  return { data: message.data, channel: stringOrNull(message.channel) };
}

function channelInstrument(channel: string | null) {
  if (channel === null) return null;
  const parts = channel.split(".");
  return parts.length >= 2 ? parts[1] : null;
}

function canonicalSymbols(rawInstrument: unknown, options: DeribitNormalizerOptions) {
  const instrument = nonEmptyString(rawInstrument ?? options.venueSymbol ?? options.symbol, "Deribit instrument");
  const normalized = normalizeVenueSymbol("deribit", instrument, options.marketType);
  return {
    symbol: options.symbol ? normalizeVenueSymbol("deribit", options.symbol, options.marketType).symbol : normalized.symbol,
    venueSymbol: normalized.venueSymbol
  };
}

function parseBookLevel(row: unknown, context: string): L2Level {
  if (!Array.isArray(row)) {
    throw new Error(`${context} level must be an array`);
  }

  const offset = typeof row[0] === "string" && row.length >= 3 ? 1 : 0;
  if (row.length < offset + 2) {
    throw new Error(`${context} level must include price and size`);
  }

  const price = positiveNumber(row[offset], `${context} price`);
  const size = finiteNumber(row[offset + 1], `${context} size`);
  if (size < 0) {
    throw new Error(`${context} size must be non-negative`);
  }
  return { price, size };
}

function parseLevels(value: unknown, context: string): L2Level[] {
  if (value === undefined || value === null) return [];
  if (!Array.isArray(value)) {
    throw new Error(`${context} levels must be an array`);
  }
  return value.map((row) => parseBookLevel(row, context));
}

function deribitBookEventType(book: RecordLike): NormalizedBookEvent["eventType"] {
  return book.prev_change_id === undefined || book.prev_change_id === null ? "snapshot" : "delta";
}

function deribitTradeSide(value: unknown): "buy" | "sell" {
  if (typeof value === "string") {
    const normalized = value.toLowerCase();
    if (normalized === "buy") return "buy";
    if (normalized === "sell") return "sell";
  }
  throw new Error("Deribit trade payload does not expose a supported side field");
}

export function normalizeDeribitBook(message: unknown, options: DeribitNormalizerOptions = {}): NormalizedBookEvent {
  const outer = asRecord(message, "message");
  const { data, channel } = notificationData(outer, "book");
  const book = asRecord(data, "book data");
  const receivedAt = options.receivedAt ?? new Date().toISOString();
  const { symbol, venueSymbol } = canonicalSymbols(book.instrument_name ?? channelInstrument(channel), options);

  return {
    exchange: "deribit",
    marketType: options.marketType ?? "perp",
    symbol,
    venueSymbol,
    source: "websocket",
    eventType: deribitBookEventType(book),
    timestamp: parseTimestamp(book.timestamp ?? outer.ts, receivedAt, "Deribit book timestamp"),
    receivedAt,
    bids: parseLevels(book.bids, "Deribit bid"),
    asks: parseLevels(book.asks, "Deribit ask"),
    firstSequence: null,
    sequence: optionalSequence(book.change_id),
    previousSequence: optionalSequence(book.prev_change_id),
    checksum: null,
    rawChannel: options.rawChannel ?? channel ?? "book",
    isBootstrap: options.isBootstrap ?? false,
    isRecovery: options.isRecovery ?? false
  };
}

export function normalizeDeribitTrades(message: unknown, options: DeribitNormalizerOptions = {}): NormalizedTradeEvent[] {
  const outer = asRecord(message, "message");
  const { data, channel } = notificationData(outer, "trade");
  const rows = Array.isArray(data) ? data : [data];
  const receivedAt = options.receivedAt ?? new Date().toISOString();

  return rows.map((row) => {
    const trade = asRecord(row, "trade data");
    const { symbol, venueSymbol } = canonicalSymbols(trade.instrument_name ?? channelInstrument(channel), options);
    const tradeId = stringOrNull(trade.trade_id ?? trade.tradeId);

    return {
      exchange: "deribit",
      marketType: options.marketType ?? "perp",
      symbol,
      venueSymbol,
      source: "websocket",
      timestamp: parseTimestamp(trade.timestamp ?? outer.ts, receivedAt, "Deribit trade timestamp"),
      receivedAt,
      tradeId,
      sequence: optionalSequence(trade.trade_seq ?? trade.sequence),
      side: deribitTradeSide(trade.direction ?? trade.side),
      price: positiveNumber(trade.price, "Deribit trade price"),
      size: positiveNumber(trade.amount ?? trade.size, "Deribit trade size"),
      rawChannel: options.rawChannel ?? channel ?? "trades",
      isLiquidation: false,
      isBlockTrade: false
    };
  });
}

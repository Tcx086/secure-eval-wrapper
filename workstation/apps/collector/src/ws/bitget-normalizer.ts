import type { L2Level, MarketType, NormalizedBookEvent, NormalizedTradeEvent } from "@oml/shared";
import { finiteNumber, nonEmptyString, optionalSequence, parseTimestamp, positiveNumber } from "./normalizer-validation";
import { normalizeVenueSymbol } from "./subscription-planner";

export interface BitgetNormalizerOptions {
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
    throw new Error(`Invalid Bitget ${context} payload`);
  }
  return value as RecordLike;
}

function dataRows(value: unknown, context: string): RecordLike[] {
  if (!Array.isArray(value)) {
    throw new Error(`Bitget ${context} data must be an array`);
  }
  return value.map((row) => asRecord(row, `${context} data`));
}

function stringOrNull(value: unknown) {
  if (typeof value === "string" || typeof value === "number") {
    return String(value);
  }
  return null;
}

function canonicalSymbols(rawInstrument: unknown, options: BitgetNormalizerOptions) {
  const instrument = nonEmptyString(rawInstrument ?? options.venueSymbol ?? options.symbol, "Bitget instrument");
  const normalized = normalizeVenueSymbol("bitget", instrument, options.marketType);
  return {
    symbol: options.symbol ? normalizeVenueSymbol("bitget", options.symbol, options.marketType).symbol : normalized.symbol,
    venueSymbol: normalized.venueSymbol
  };
}

function parseLevels(value: unknown, context: string): L2Level[] {
  if (value === undefined || value === null) return [];
  if (!Array.isArray(value)) {
    throw new Error(`${context} levels must be an array`);
  }

  return value.map((row) => {
    if (!Array.isArray(row) || row.length < 2) {
      throw new Error(`${context} level must include price and size`);
    }
    const price = positiveNumber(row[0], `${context} price`);
    const size = finiteNumber(row[1], `${context} size`);
    if (size < 0) {
      throw new Error(`${context} size must be non-negative`);
    }
    return { price, size };
  });
}

function bitgetBookEventType(action: unknown): NormalizedBookEvent["eventType"] {
  return typeof action === "string" && action.toLowerCase() === "update" ? "delta" : "snapshot";
}

function bitgetTradeSide(value: unknown): "buy" | "sell" {
  if (typeof value === "string") {
    const normalized = value.toLowerCase();
    if (normalized === "buy") return "buy";
    if (normalized === "sell") return "sell";
  }
  throw new Error("Bitget trade payload does not expose a supported side field");
}

export function normalizeBitgetBook(message: unknown, options: BitgetNormalizerOptions = {}): NormalizedBookEvent {
  const outer = asRecord(message, "message");
  const arg = asRecord(outer.arg, "arg");
  const rows = dataRows(outer.data, "book");
  if (rows.length === 0) {
    throw new Error("Bitget book data must include at least one row");
  }

  const book = rows[0];
  const receivedAt = options.receivedAt ?? new Date().toISOString();
  const { symbol, venueSymbol } = canonicalSymbols(book.instId ?? book.symbol ?? arg.instId, options);
  const channel = options.rawChannel ?? stringOrNull(arg.channel) ?? "books";

  return {
    exchange: "bitget",
    marketType: options.marketType ?? "perp",
    symbol,
    venueSymbol,
    source: "websocket",
    eventType: bitgetBookEventType(outer.action),
    timestamp: parseTimestamp(book.ts ?? outer.ts, receivedAt, "Bitget book timestamp"),
    receivedAt,
    bids: parseLevels(book.bids, "Bitget bid"),
    asks: parseLevels(book.asks, "Bitget ask"),
    firstSequence: null,
    sequence: optionalSequence(book.seq),
    previousSequence: null,
    checksum: optionalSequence(book.checksum),
    rawChannel: channel,
    isBootstrap: options.isBootstrap ?? false,
    isRecovery: options.isRecovery ?? false
  };
}

export function normalizeBitgetTrades(message: unknown, options: BitgetNormalizerOptions = {}): NormalizedTradeEvent[] {
  const outer = asRecord(message, "message");
  const arg = asRecord(outer.arg, "arg");
  const rows = dataRows(outer.data, "trade");
  const receivedAt = options.receivedAt ?? new Date().toISOString();
  const channel = options.rawChannel ?? stringOrNull(arg.channel) ?? "trade";

  return rows.map((row) => {
    const { symbol, venueSymbol } = canonicalSymbols(row.instId ?? row.symbol ?? arg.instId, options);
    const tradeId = stringOrNull(row.tradeId ?? row.trade_id ?? row.id);

    return {
      exchange: "bitget",
      marketType: options.marketType ?? "perp",
      symbol,
      venueSymbol,
      source: "websocket",
      timestamp: parseTimestamp(row.ts ?? outer.ts, receivedAt, "Bitget trade timestamp"),
      receivedAt,
      tradeId,
      sequence: optionalSequence(row.tradeId ?? row.trade_id ?? row.id),
      side: bitgetTradeSide(row.side),
      price: positiveNumber(row.price ?? row.px, "Bitget trade price"),
      size: positiveNumber(row.size ?? row.sz ?? row.qty, "Bitget trade size"),
      rawChannel: channel,
      isLiquidation: false,
      isBlockTrade: false
    };
  });
}

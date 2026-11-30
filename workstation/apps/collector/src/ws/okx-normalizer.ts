import type { L2Level, MarketType, NormalizedBookEvent, NormalizedTradeEvent } from "@oml/shared";
import { finiteNumber, nonEmptyString, optionalSequence, parseTimestamp, positiveNumber } from "./normalizer-validation";
import { normalizeVenueSymbol } from "./subscription-planner";

export interface OkxNormalizerOptions {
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
    throw new Error(`Invalid OKX ${context} payload`);
  }
  return value as RecordLike;
}

function dataRows(value: unknown, context: string): RecordLike[] {
  if (!Array.isArray(value)) {
    throw new Error(`OKX ${context} data must be an array`);
  }
  return value.map((row) => asRecord(row, `${context} data`));
}

function stringOrNull(value: unknown) {
  if (typeof value === "string" || typeof value === "number") {
    return String(value);
  }
  return null;
}

function canonicalSymbols(rawInstrument: unknown, options: OkxNormalizerOptions) {
  const instrument = nonEmptyString(rawInstrument ?? options.venueSymbol ?? options.symbol, "OKX instrument");
  const normalized = normalizeVenueSymbol("okx", instrument, options.marketType);
  return {
    symbol: options.symbol ? normalizeVenueSymbol("okx", options.symbol, options.marketType).symbol : normalized.symbol,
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

function okxBookEventType(action: unknown): NormalizedBookEvent["eventType"] {
  return typeof action === "string" && action.toLowerCase() === "update" ? "delta" : "snapshot";
}

function okxTradeSide(value: unknown): "buy" | "sell" {
  if (typeof value === "string") {
    const normalized = value.toLowerCase();
    if (normalized === "buy") return "buy";
    if (normalized === "sell") return "sell";
  }
  throw new Error("OKX trade payload does not expose a supported side field");
}

export function normalizeOkxBook(message: unknown, options: OkxNormalizerOptions = {}): NormalizedBookEvent {
  const outer = asRecord(message, "message");
  const arg = asRecord(outer.arg, "arg");
  const rows = dataRows(outer.data, "book");
  if (rows.length === 0) {
    throw new Error("OKX book data must include at least one row");
  }

  const book = rows[0];
  const receivedAt = options.receivedAt ?? new Date().toISOString();
  const { symbol, venueSymbol } = canonicalSymbols(book.instId ?? arg.instId, options);
  const channel = options.rawChannel ?? stringOrNull(arg.channel) ?? "books";

  return {
    exchange: "okx",
    marketType: options.marketType ?? "perp",
    symbol,
    venueSymbol,
    source: "websocket",
    eventType: okxBookEventType(outer.action),
    timestamp: parseTimestamp(book.ts ?? outer.ts, receivedAt, "OKX book timestamp"),
    receivedAt,
    bids: parseLevels(book.bids, "OKX bid"),
    asks: parseLevels(book.asks, "OKX ask"),
    firstSequence: null,
    sequence: optionalSequence(book.seqId),
    previousSequence: optionalSequence(book.prevSeqId),
    checksum: optionalSequence(book.checksum),
    rawChannel: channel,
    isBootstrap: options.isBootstrap ?? false,
    isRecovery: options.isRecovery ?? false
  };
}

export function normalizeOkxTrades(message: unknown, options: OkxNormalizerOptions = {}): NormalizedTradeEvent[] {
  const outer = asRecord(message, "message");
  const arg = asRecord(outer.arg, "arg");
  const rows = dataRows(outer.data, "trade");
  const receivedAt = options.receivedAt ?? new Date().toISOString();
  const channel = options.rawChannel ?? stringOrNull(arg.channel) ?? "trades";

  return rows.map((row) => {
    const { symbol, venueSymbol } = canonicalSymbols(row.instId ?? arg.instId, options);
    const tradeId = stringOrNull(row.tradeId ?? row.trade_id);

    return {
      exchange: "okx",
      marketType: options.marketType ?? "perp",
      symbol,
      venueSymbol,
      source: "websocket",
      timestamp: parseTimestamp(row.ts ?? outer.ts, receivedAt, "OKX trade timestamp"),
      receivedAt,
      tradeId,
      sequence: optionalSequence(row.tradeId ?? row.trade_id),
      side: okxTradeSide(row.side),
      price: positiveNumber(row.px, "OKX trade price"),
      size: positiveNumber(row.sz, "OKX trade size"),
      rawChannel: channel,
      isLiquidation: false,
      isBlockTrade: false
    };
  });
}

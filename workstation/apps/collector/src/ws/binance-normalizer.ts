import type { L2Level, MarketType, NormalizedBookEvent, NormalizedTradeEvent } from "@oml/shared";
import { finiteNumber, nonEmptyString, optionalSequence, parseTimestamp, positiveNumber } from "./normalizer-validation";
import { normalizeVenueSymbol } from "./subscription-planner";

export interface BinanceNormalizerOptions {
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
    throw new Error(`Invalid Binance ${context} payload`);
  }
  return value as RecordLike;
}

function unwrapCombinedPayload(value: unknown) {
  const outer = asRecord(value, "message");
  if (typeof outer.data === "object" && outer.data !== null) {
    return {
      data: outer.data as RecordLike,
      stream: typeof outer.stream === "string" ? outer.stream : null
    };
  }
  return { data: outer, stream: null };
}

function stringOrNull(value: unknown) {
  if (typeof value === "string" || typeof value === "number") {
    return String(value);
  }
  return null;
}

function canonicalSymbols(data: RecordLike, options: BinanceNormalizerOptions) {
  const venueSymbol = nonEmptyString(options.venueSymbol ?? data.s ?? options.symbol, "Binance symbol");
  const normalized = normalizeVenueSymbol("binance", venueSymbol, options.marketType);
  return {
    symbol: options.symbol ? normalizeVenueSymbol("binance", nonEmptyString(options.symbol, "Binance symbol"), options.marketType).symbol : normalized.symbol,
    venueSymbol: normalized.venueSymbol
  };
}

function parseLevels(value: unknown, context: string): L2Level[] {
  if (!Array.isArray(value)) {
    return [];
  }

  return value
    .map((row) => {
      if (!Array.isArray(row) || row.length < 2) return null;
      try {
        const price = positiveNumber(row[0], `${context} price`);
        const size = finiteNumber(row[1], `${context} size`);
        if (size < 0) return null;
        return { price, size };
      } catch {
        return null;
      }
    })
    .filter((row): row is L2Level => row !== null);
}

export function normalizeBinanceDepthUpdate(message: unknown, options: BinanceNormalizerOptions = {}): NormalizedBookEvent {
  const { data, stream } = unwrapCombinedPayload(message);
  const receivedAt = options.receivedAt ?? new Date().toISOString();
  const { symbol, venueSymbol } = canonicalSymbols(data, options);

  return {
    exchange: "binance",
    marketType: options.marketType ?? "perp",
    symbol,
    venueSymbol,
    source: "websocket",
    eventType: "delta",
    timestamp: parseTimestamp(data.E ?? data.T, receivedAt, "Binance depth timestamp"),
    receivedAt,
    bids: parseLevels(data.b ?? data.bids, "Binance bid level"),
    asks: parseLevels(data.a ?? data.asks, "Binance ask level"),
    firstSequence: optionalSequence(data.U),
    sequence: optionalSequence(data.u),
    previousSequence: optionalSequence(data.pu),
    checksum: null,
    rawChannel: options.rawChannel ?? stream ?? "depth",
    isBootstrap: options.isBootstrap ?? false,
    isRecovery: options.isRecovery ?? false
  };
}

function binanceTradeSide(data: RecordLike): "buy" | "sell" {
  const buyerMaker = data.m ?? data.isBuyerMaker;
  if (typeof buyerMaker === "boolean") {
    // Binance exposes whether the buyer was maker; taker/aggressor side is sell when the buyer made the book.
    return buyerMaker ? "sell" : "buy";
  }

  throw new Error("Binance trade payload does not expose a supported side field");
}

export function normalizeBinanceTrade(message: unknown, options: BinanceNormalizerOptions = {}): NormalizedTradeEvent {
  const { data, stream } = unwrapCombinedPayload(message);
  const receivedAt = options.receivedAt ?? new Date().toISOString();
  const { symbol, venueSymbol } = canonicalSymbols(data, options);
  const tradeId = stringOrNull(data.a ?? data.t);

  return {
    exchange: "binance",
    marketType: options.marketType ?? "perp",
    symbol,
    venueSymbol,
    source: "websocket",
    timestamp: parseTimestamp(data.T ?? data.E, receivedAt, "Binance trade timestamp"),
    receivedAt,
    tradeId,
    sequence: optionalSequence(data.a ?? data.t),
    side: binanceTradeSide(data),
    price: positiveNumber(data.p ?? data.price, "Binance trade price"),
    size: positiveNumber(data.q ?? data.qty, "Binance trade size"),
    rawChannel: options.rawChannel ?? stream ?? stringOrNull(data.e) ?? "trade",
    isLiquidation: false,
    isBlockTrade: false
  };
}

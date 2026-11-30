import type { L2Level, MarketType, NormalizedBookEvent, NormalizedTradeEvent } from "@oml/shared";
import { finiteNumber, nonEmptyString, optionalSequence, parseTimestamp, positiveNumber } from "./normalizer-validation";
import { normalizeVenueSymbol } from "./subscription-planner";

export interface BybitNormalizerOptions {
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
    throw new Error(`Invalid Bybit ${context} payload`);
  }
  return value as RecordLike;
}

function stringOrNull(value: unknown) {
  if (typeof value === "string" || typeof value === "number") {
    return String(value);
  }
  return null;
}

function topicSymbol(topic: unknown) {
  if (typeof topic !== "string") return null;
  const parts = topic.split(".");
  if (topic.startsWith("orderbook.")) {
    return parts.length >= 3 ? parts[parts.length - 1] : null;
  }
  return parts.length >= 2 ? parts[parts.length - 1] : null;
}

function canonicalSymbols(rawSymbol: unknown, options: BybitNormalizerOptions) {
  const source = nonEmptyString(rawSymbol ?? options.venueSymbol ?? options.symbol, "Bybit symbol");
  const normalized = normalizeVenueSymbol("bybit", source, options.marketType);
  return {
    symbol: options.symbol ? normalizeVenueSymbol("bybit", options.symbol, options.marketType).symbol : normalized.symbol,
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

function bybitBookEventType(value: unknown): NormalizedBookEvent["eventType"] {
  return typeof value === "string" && value.toLowerCase() === "delta" ? "delta" : "snapshot";
}

function bybitTradeSide(value: unknown): "buy" | "sell" {
  if (typeof value === "string") {
    const normalized = value.toLowerCase();
    if (normalized === "buy") return "buy";
    if (normalized === "sell") return "sell";
  }
  throw new Error("Bybit trade payload does not expose a supported side field");
}

export function normalizeBybitOrderBook(message: unknown, options: BybitNormalizerOptions = {}): NormalizedBookEvent {
  const outer = asRecord(message, "message");
  const data = asRecord(outer.data, "orderbook data");
  const receivedAt = options.receivedAt ?? new Date().toISOString();
  const { symbol, venueSymbol } = canonicalSymbols(data.s ?? topicSymbol(outer.topic), options);
  const channel = options.rawChannel ?? stringOrNull(outer.topic) ?? "orderbook";

  return {
    exchange: "bybit",
    marketType: options.marketType ?? "perp",
    symbol,
    venueSymbol,
    source: "websocket",
    eventType: bybitBookEventType(outer.type),
    timestamp: parseTimestamp(data.cts ?? outer.ts, receivedAt, "Bybit orderbook timestamp"),
    receivedAt,
    bids: parseLevels(data.b, "Bybit bid"),
    asks: parseLevels(data.a, "Bybit ask"),
    firstSequence: optionalSequence(data.seq),
    sequence: optionalSequence(data.u ?? data.seq),
    previousSequence: null,
    checksum: null,
    rawChannel: channel,
    isBootstrap: options.isBootstrap ?? false,
    isRecovery: options.isRecovery ?? false
  };
}

export function normalizeBybitTrades(message: unknown, options: BybitNormalizerOptions = {}): NormalizedTradeEvent[] {
  const outer = asRecord(message, "message");
  if (!Array.isArray(outer.data)) {
    throw new Error("Bybit trade data must be an array");
  }
  const receivedAt = options.receivedAt ?? new Date().toISOString();
  const channel = options.rawChannel ?? stringOrNull(outer.topic) ?? "publicTrade";

  return outer.data.map((row) => {
    const trade = asRecord(row, "trade data");
    const { symbol, venueSymbol } = canonicalSymbols(trade.s ?? topicSymbol(outer.topic), options);
    const tradeId = stringOrNull(trade.i ?? trade.tradeId);

    return {
      exchange: "bybit",
      marketType: options.marketType ?? "perp",
      symbol,
      venueSymbol,
      source: "websocket",
      timestamp: parseTimestamp(trade.T ?? outer.ts, receivedAt, "Bybit trade timestamp"),
      receivedAt,
      tradeId,
      sequence: optionalSequence(trade.i ?? trade.tradeId),
      side: bybitTradeSide(trade.S),
      price: positiveNumber(trade.p, "Bybit trade price"),
      size: positiveNumber(trade.v, "Bybit trade size"),
      rawChannel: channel,
      isLiquidation: false,
      isBlockTrade: typeof trade.BT === "boolean" ? trade.BT : false
    };
  });
}

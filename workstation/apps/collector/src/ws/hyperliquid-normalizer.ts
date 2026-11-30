import type { L2Level, NormalizedBookEvent, NormalizedTradeEvent } from "@oml/shared";
import { finiteNumber, nonEmptyString, parseTimestamp, positiveNumber } from "./normalizer-validation";
import { normalizeVenueSymbol } from "./subscription-planner";

export interface HyperliquidNormalizerOptions {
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
    throw new Error(`Invalid Hyperliquid ${context} payload`);
  }
  return value as RecordLike;
}

function unwrapChannelPayload(value: unknown) {
  const outer = asRecord(value, "message");
  if (typeof outer.data === "object" && outer.data !== null) {
    return {
      data: outer.data,
      channel: typeof outer.channel === "string" ? outer.channel : null
    };
  }
  return { data: outer, channel: null };
}

function stringOrNull(value: unknown) {
  if (typeof value === "string" || typeof value === "number") {
    return String(value);
  }
  return null;
}

function canonicalSymbols(coinValue: unknown, options: HyperliquidNormalizerOptions) {
  const rawCoin = nonEmptyString(coinValue ?? options.venueSymbol ?? options.symbol, "Hyperliquid coin");
  const normalized = normalizeVenueSymbol("hyperliquid", options.symbol ?? rawCoin);
  const venueNormalized = normalizeVenueSymbol("hyperliquid", options.venueSymbol ?? rawCoin);
  return {
    symbol: normalized.symbol,
    venueSymbol: venueNormalized.venueSymbol
  };
}

function parseLevelSide(value: unknown, context: string): L2Level[] {
  if (!Array.isArray(value)) return [];

  return value
    .map((row) => {
      if (typeof row !== "object" || row === null || Array.isArray(row)) return null;
      const level = row as RecordLike;
      try {
        const price = positiveNumber(level.px, `${context} price`);
        const size = finiteNumber(level.sz, `${context} size`);
        if (size < 0) return null;
        return { price, size };
      } catch {
        return null;
      }
    })
    .filter((row): row is L2Level => row !== null);
}

function hyperliquidTradeSide(value: unknown): "buy" | "sell" {
  if (value === "B" || value === "buy" || value === "BUY") return "buy";
  if (value === "A" || value === "S" || value === "sell" || value === "SELL") return "sell";
  throw new Error("Hyperliquid trade payload does not expose a supported side field");
}

export function normalizeHyperliquidL2Book(message: unknown, options: HyperliquidNormalizerOptions = {}): NormalizedBookEvent {
  const { data, channel } = unwrapChannelPayload(message);
  const book = asRecord(data, "l2Book data");
  const receivedAt = options.receivedAt ?? new Date().toISOString();
  const { symbol, venueSymbol } = canonicalSymbols(book.coin, options);
  const levels = Array.isArray(book.levels) ? book.levels : [];

  return {
    exchange: "hyperliquid",
    marketType: "perp",
    symbol,
    venueSymbol,
    source: "websocket",
    eventType: "snapshot",
    timestamp: parseTimestamp(book.time, receivedAt, "Hyperliquid l2Book timestamp"),
    receivedAt,
    bids: parseLevelSide(levels[0], "Hyperliquid bid level"),
    asks: parseLevelSide(levels[1], "Hyperliquid ask level"),
    firstSequence: null,
    sequence: null,
    previousSequence: null,
    checksum: null,
    rawChannel: options.rawChannel ?? channel ?? "l2Book",
    isBootstrap: options.isBootstrap ?? false,
    isRecovery: options.isRecovery ?? false
  };
}

export function normalizeHyperliquidTrades(message: unknown, options: HyperliquidNormalizerOptions = {}): NormalizedTradeEvent[] {
  const { data, channel } = unwrapChannelPayload(message);
  const rows = Array.isArray(data) ? data : [data];
  const receivedAt = options.receivedAt ?? new Date().toISOString();

  return rows.map((row) => {
    const trade = asRecord(row, "trade data");
    const { symbol, venueSymbol } = canonicalSymbols(trade.coin, options);

    return {
      exchange: "hyperliquid",
      marketType: "perp",
      symbol,
      venueSymbol,
      source: "websocket",
      timestamp: parseTimestamp(trade.time, receivedAt, "Hyperliquid trade timestamp"),
      receivedAt,
      tradeId: stringOrNull(trade.tid ?? trade.hash),
      sequence: null,
      // Hyperliquid public trades encode B as buyer/taker and A/S as seller/taker in current fixture-shaped payloads.
      side: hyperliquidTradeSide(trade.side),
      price: positiveNumber(trade.px, "Hyperliquid trade price"),
      size: positiveNumber(trade.sz, "Hyperliquid trade size"),
      rawChannel: options.rawChannel ?? channel ?? "trades",
      isLiquidation: false,
      isBlockTrade: false
    };
  });
}

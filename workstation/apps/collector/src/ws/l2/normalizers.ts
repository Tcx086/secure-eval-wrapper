import { prepareLevel } from "./prepared-frame";
import { L2Error, type ExactBookFact, type ExactL2Level, type L2Symbol, type L2VenueSymbol } from "./types";

type JsonObject = Record<string, unknown>;

export interface ExactNormalizerOptions {
  cycleId: string;
  receivedTime: string;
  availableTime?: string;
  localFrameOrdinal?: string;
  venueSymbol?: L2VenueSymbol;
}

export function normalizeBinanceDepth(rawPayload: string, options: ExactNormalizerOptions): ExactBookFact {
  const data = unwrap(parseRaw(rawPayload, ["E", "T", "U", "u", "pu"]));
  const venueSymbol = text(data.s, "Binance symbol");
  assertVenueSymbol(venueSymbol, "Binance symbol");
  return baseFact("binance", "websocket", "delta", venueSymbol, text(data.E ?? data.T, "Binance event time"), options, {
    bids: exactLevels(data.b ?? data.bids, "Binance bids"),
    asks: exactLevels(data.a ?? data.asks, "Binance asks"),
    integrity: {
      venue: "binance",
      kind: "delta",
      firstUpdateId: integerText(data.U, "Binance U"),
      finalUpdateId: integerText(data.u, "Binance u"),
      previousFinalUpdateId: integerText(data.pu, "Binance pu")
    }
  });
}

export function normalizeBinanceSnapshot(rawPayload: string, options: ExactNormalizerOptions): ExactBookFact {
  const data = object(parseRaw(rawPayload, ["lastUpdateId", "E", "T"]), "Binance snapshot");
  const venueSymbol = options.venueSymbol ?? "BTCUSDT";
  if (!venueSymbol.endsWith("USDT") || venueSymbol.includes("-")) throw new L2Error("PROTOCOL_VIOLATION", "Invalid Binance snapshot symbol");
  return baseFact("binance", "rest", "snapshot", venueSymbol, text(data.E ?? data.T ?? options.receivedTime, "Binance snapshot time"), options, {
    bids: exactLevels(data.bids, "Binance snapshot bids"),
    asks: exactLevels(data.asks, "Binance snapshot asks"),
    integrity: { venue: "binance", kind: "snapshot", lastUpdateId: integerText(data.lastUpdateId, "Binance lastUpdateId") }
  });
}

export function normalizeOkxBook(rawPayload: string, options: ExactNormalizerOptions): ExactBookFact {
  const outer = object(parseRaw(rawPayload, ["seqId", "prevSeqId", "checksum", "ts"]), "OKX message");
  const arg = object(outer.arg, "OKX arg");
  const rows = array(outer.data, "OKX data");
  if (rows.length !== 1) throw new L2Error("PROTOCOL_VIOLATION", "OKX book frame must contain one row");
  const data = object(rows[0], "OKX book data");
  const venueSymbol = text(data.instId ?? arg.instId, "OKX instrument");
  assertVenueSymbol(venueSymbol, "OKX instrument");
  const action = text(outer.action, "OKX action");
  if (action !== "snapshot" && action !== "update") throw new L2Error("PROTOCOL_VIOLATION", "Unexpected OKX action");
  const checksum = data.checksum === undefined ? undefined : integerText(data.checksum, "OKX deprecated checksum");
  return baseFact("okx", "websocket", action === "snapshot" ? "snapshot" : "delta", venueSymbol, text(data.ts, "OKX event time"), options, {
    bids: exactLevels(data.bids, "OKX bids"),
    asks: exactLevels(data.asks, "OKX asks"),
    integrity: {
      venue: "okx",
      seqId: integerText(data.seqId, "OKX seqId"),
      prevSeqId: integerText(data.prevSeqId, "OKX prevSeqId"),
      ...(checksum === undefined ? {} : { deprecatedChecksum: checksum })
    }
  });
}

export function normalizeBybitBook(rawPayload: string, options: ExactNormalizerOptions): ExactBookFact {
  const outer = object(parseRaw(rawPayload, ["ts", "cts", "u", "seq"]), "Bybit message");
  const data = object(outer.data, "Bybit data");
  const venueSymbol = text(data.s, "Bybit symbol");
  assertVenueSymbol(venueSymbol, "Bybit symbol");
  const updateId = integerText(data.u, "Bybit u");
  const type = text(outer.type, "Bybit type");
  if (type !== "snapshot" && type !== "delta") throw new L2Error("PROTOCOL_VIOLATION", "Unexpected Bybit type");
  const eventType = updateId === "1" ? "snapshot" : type;
  return baseFact("bybit", "websocket", eventType, venueSymbol, text(data.cts ?? outer.cts ?? outer.ts, "Bybit event time"), options, {
    bids: exactLevels(data.b, "Bybit bids"),
    asks: exactLevels(data.a, "Bybit asks"),
    integrity: {
      venue: "bybit",
      updateId,
      crossSequence: integerText(data.seq, "Bybit seq"),
      continuity: "monotonic-only"
    }
  });
}

function baseFact(
  venue: ExactBookFact["venue"],
  source: ExactBookFact["source"],
  eventType: ExactBookFact["eventType"],
  venueSymbol: ExactBookFact["venueSymbol"],
  exchangeEventTime: string,
  options: ExactNormalizerOptions,
  tail: Pick<ExactBookFact, "bids" | "asks" | "integrity">
): ExactBookFact {
  return {
    schemaVersion: 1,
    venue,
    market: "perpetual",
    symbol: canonicalSymbol(venueSymbol),
    venueSymbol,
    source,
    eventType,
    exchangeEventTime,
    receivedTime: options.receivedTime,
    availableTime: options.availableTime ?? options.receivedTime,
    cycleId: options.cycleId,
    ...(options.localFrameOrdinal === undefined ? {} : { localFrameOrdinal: options.localFrameOrdinal }),
    ...tail
  };
}

function assertVenueSymbol(value: string, context: string): asserts value is L2VenueSymbol {
  if (!["BTCUSDT", "ETHUSDT", "BTC-USDT-SWAP", "ETH-USDT-SWAP"].includes(value)) throw new L2Error("PROTOCOL_VIOLATION", `Unexpected ${context}`);
}

function canonicalSymbol(venueSymbol: L2VenueSymbol): L2Symbol {
  return venueSymbol.startsWith("ETH") ? "ETHUSDT" : "BTCUSDT";
}

function exactLevels(value: unknown, context: string): ExactL2Level[] {
  return array(value, context).map((value) => {
    const row = array(value, `${context} row`);
    if (row.length < 2) throw new L2Error("PROTOCOL_VIOLATION", `${context} row requires price and size`);
    const level = { priceText: text(row[0], `${context} price`), sizeText: text(row[1], `${context} size`) };
    prepareLevel(level);
    return level;
  });
}

function parseRaw(rawPayload: string, integerKeys: readonly string[]): unknown {
  if (typeof rawPayload !== "string" || rawPayload.length === 0) throw new L2Error("PROTOCOL_VIOLATION", "Raw payload is empty");
  let lossless = rawPayload;
  for (const key of integerKeys) {
    const pattern = new RegExp(`("${key}"\\s*:\\s*)(-?\\d+)(?=\\s*[,}])`, "g");
    lossless = lossless.replace(pattern, "$1\"$2\"");
  }
  try {
    return JSON.parse(lossless);
  } catch {
    throw new L2Error("PROTOCOL_VIOLATION", "Invalid JSON payload");
  }
}

function unwrap(value: unknown): JsonObject {
  const outer = object(value, "Binance message");
  return outer.data === undefined ? outer : object(outer.data, "Binance combined data");
}

function object(value: unknown, context: string): JsonObject {
  if (typeof value !== "object" || value === null || Array.isArray(value)) throw new L2Error("PROTOCOL_VIOLATION", `${context} must be an object`);
  return value as JsonObject;
}

function array(value: unknown, context: string): unknown[] {
  if (!Array.isArray(value)) throw new L2Error("PROTOCOL_VIOLATION", `${context} must be an array`);
  return value;
}

function text(value: unknown, context: string): string {
  if (typeof value !== "string" || value.length === 0) throw new L2Error("PROTOCOL_VIOLATION", `${context} must be a non-empty string`);
  return value;
}

function integerText(value: unknown, context: string): string {
  const valueText = text(value, context);
  if (!/^-?\d+$/.test(valueText)) throw new L2Error("PROTOCOL_VIOLATION", `${context} must be an integer`);
  return valueText;
}

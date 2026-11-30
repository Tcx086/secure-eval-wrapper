import { parseInteger, parsePrice, parseSize, type ExactDecimal } from "./decimal";
import { L2Error, type ExactBookFact, type ExactL2Level } from "./types";

export interface PreparedLevel {
  sourceLevel: ExactL2Level;
  sourcePriceText: string;
  sourceSizeText: string;
  parsedPrice: ExactDecimal;
  parsedSize: ExactDecimal;
  canonicalPriceKey: string;
}

export interface PreparedExactBookFact {
  originalFact: ExactBookFact;
  bids: readonly PreparedLevel[];
  asks: readonly PreparedLevel[];
}

const preparedLevelSymbol = Symbol("preparedExactL2Level");
type PreparedLevelCarrier = ExactL2Level & {
  [preparedLevelSymbol]?: PreparedLevel;
};

export function prepareAndValidateFact(fact: ExactBookFact): PreparedExactBookFact {
  if (fact.schemaVersion !== 1 || fact.market !== "perpetual" || !["BTCUSDT", "ETHUSDT"].includes(fact.symbol) || fact.integrity.venue !== fact.venue) {
    throw new L2Error("PROTOCOL_VIOLATION");
  }
  if (parseInteger(fact.availableTime) < parseInteger(fact.receivedTime)) throw new L2Error("CAUSAL_TIME_VIOLATION");
  if (fact.localFrameOrdinal !== undefined && parseInteger(fact.localFrameOrdinal) < 0n) throw new L2Error("PROTOCOL_VIOLATION");
  return { originalFact: fact, bids: prepareLevels(fact.bids), asks: prepareLevels(fact.asks) };
}

function prepareLevels(levels: readonly ExactL2Level[]): PreparedLevel[] {
  const seen = new Set<string>();
  return levels.map((sourceLevel) => {
    const prepared = prepareLevel(sourceLevel);
    if (seen.has(prepared.canonicalPriceKey)) throw new L2Error("DUPLICATE_PRICE_IN_FRAME");
    seen.add(prepared.canonicalPriceKey);
    return prepared;
  });
}

export function prepareLevel(sourceLevel: ExactL2Level): PreparedLevel {
  const carrier = sourceLevel as PreparedLevelCarrier, cached = carrier[preparedLevelSymbol];
  if (cached?.sourcePriceText === sourceLevel.priceText && cached.sourceSizeText === sourceLevel.sizeText) return cached;
  const parsedPrice = parsePrice(sourceLevel.priceText), parsedSize = parseSize(sourceLevel.sizeText);
  const prepared = { sourceLevel, sourcePriceText: sourceLevel.priceText, sourceSizeText: sourceLevel.sizeText,
    parsedPrice, parsedSize, canonicalPriceKey: parsedPrice.canonicalText };
  if (Object.isExtensible(carrier)) carrier[preparedLevelSymbol] = prepared;
  return prepared;
}

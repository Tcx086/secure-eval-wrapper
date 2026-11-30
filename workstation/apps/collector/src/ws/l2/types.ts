export type L2Venue = "binance" | "okx" | "bybit";
export type L2Symbol = "BTCUSDT" | "ETHUSDT";
export type L2VenueSymbol = L2Symbol | "BTC-USDT-SWAP" | "ETH-USDT-SWAP";
export type TrustState = "AWAITING_SNAPSHOT" | "LIVE" | "UNTRUSTED" | "RESYNCING";
export type L2ReasonCode =
  | "INVALID_DECIMAL"
  | "INVALID_PRICE"
  | "INVALID_SIZE"
  | "DUPLICATE_PRICE_IN_FRAME"
  | "CAUSAL_TIME_VIOLATION"
  | "CYCLE_MISMATCH"
  | "SEQUENCE_MISMATCH"
  | "BOOTSTRAP_ALIGNMENT_FAILED"
  | "BOOTSTRAP_BUFFER_OVERFLOW"
  | "SNAPSHOT_REQUIRED"
  | "CROSSED_BOOK"
  | "EMPTY_BOOK_SIDE"
  | "PROTOCOL_VIOLATION";

export interface ExactL2Level {
  priceText: string;
  sizeText: string;
}

export interface BinanceDeltaIntegrity {
  venue: "binance";
  kind: "delta";
  firstUpdateId: string;
  finalUpdateId: string;
  previousFinalUpdateId: string;
}

export interface BinanceSnapshotIntegrity {
  venue: "binance";
  kind: "snapshot";
  lastUpdateId: string;
}

export interface OkxIntegrity {
  venue: "okx";
  seqId: string;
  prevSeqId: string;
  deprecatedChecksum?: string;
}

export interface BybitIntegrity {
  venue: "bybit";
  updateId: string;
  crossSequence: string;
  continuity: "monotonic-only";
}

export type VenueIntegrity = BinanceDeltaIntegrity | BinanceSnapshotIntegrity | OkxIntegrity | BybitIntegrity;

export interface ExactBookFact {
  schemaVersion: 1;
  venue: L2Venue;
  market: "perpetual";
  symbol: L2Symbol;
  venueSymbol: L2VenueSymbol;
  source: "websocket" | "rest";
  eventType: "snapshot" | "delta";
  exchangeEventTime: string;
  receivedTime: string;
  availableTime: string;
  cycleId: string;
  localFrameOrdinal?: string;
  bids: readonly ExactL2Level[];
  asks: readonly ExactL2Level[];
  integrity: VenueIntegrity;
}

export interface TrustedBookView {
  venue: L2Venue;
  market: "perpetual";
  symbol: L2Symbol;
  venueSymbol: ExactBookFact["venueSymbol"];
  cycleId: string;
  latestNativeIntegrity: VenueIntegrity;
  latestReceivedTime: string;
  latestAvailableTime: string;
  bestBid: ExactL2Level;
  bestAsk: ExactL2Level;
  bids: readonly ExactL2Level[];
  asks: readonly ExactL2Level[];
  bidDepth: number;
  askDepth: number;
}

export interface TrustedTopNBookView extends Omit<TrustedBookView, "bids" | "asks"> {
  bids: readonly ExactL2Level[];
  asks: readonly ExactL2Level[];
  requestedDepth: number;
}

export interface ApplyResult {
  accepted: boolean;
  reason: L2ReasonCode | null;
  trustBefore: TrustState;
  trustAfter: TrustState;
}

export class L2Error extends Error {
  constructor(readonly code: L2ReasonCode, message: string = code) {
    super(message);
  }
}

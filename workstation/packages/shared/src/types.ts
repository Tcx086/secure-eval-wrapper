import type { ApiSource } from "@oml/contracts";

export type { ApiResponse, ApiResponseMeta, ApiSource } from "@oml/contracts";

export type ExchangeName =
  | "binance"
  | "hyperliquid"
  | "okx"
  | "bybit"
  | "coinbase"
  | "kraken"
  | "deribit"
  | "bitget";

export type MarketType = "spot" | "perp" | "futures" | "options";
export type VenueCoverageStatus = "live" | "partial" | "unavailable" | "planned";
export type VenueFieldName =
  | "candles"
  | "l2"
  | "trades"
  | "ticker24h"
  | "funding"
  | "openInterest"
  | "markPrice"
  | "indexPrice"
  | "liquidations";
export type FieldVerificationStatus =
  | "verified"
  | "partial"
  | "unavailable"
  | "auth_required"
  | "unsupported"
  | "rate_limited"
  | "failed";
export type RequestErrorClassification =
  | "auth"
  | "unsupported"
  | "rate_limit"
  | "timeout"
  | "server_error"
  | "network"
  | "bad_response"
  | "unknown";
export type WeightingMethod =
  | "equal"
  | "quote_volume"
  | "base_volume"
  | "open_interest"
  | "depth_5bps"
  | "reliability_adjusted";

export type Regime =
  | "Healthy Liquidity"
  | "Thin Liquidity"
  | "Leveraged Build-up"
  | "Forced Deleveraging Risk"
  | "Volatile Breakout"
  | "Exchange Divergence";

export interface SymbolConfig {
  base: string;
  quote: string;
  symbol: string;
  binanceSymbol: string;
  hyperliquidSymbol: string;
  marketType: MarketType;
}

export interface Candle {
  symbol: string;
  exchange: ExchangeName;
  interval: "1m" | "5m" | string;
  timestamp: string;
  open: number;
  high: number;
  low: number;
  close: number;
  volume: number;
}

export interface L2Level {
  price: number;
  size: number;
}

export interface L2Snapshot {
  symbol: string;
  exchange: ExchangeName;
  timestamp: string;
  bids: L2Level[];
  asks: L2Level[];
}

export interface Trade {
  symbol: string;
  exchange: ExchangeName;
  timestamp: string;
  side: "buy" | "sell";
  price: number;
  size: number;
}

export interface TradeBucket {
  symbol: string;
  exchange: ExchangeName;
  timestamp: string;
  buyVolume: number;
  sellVolume: number;
  tradeCount: number;
  largeTradeCount: number;
}

export interface FundingData {
  symbol: string;
  exchange: ExchangeName;
  timestamp: string;
  fundingRate: number;
  nextFundingTime?: string;
}

export interface OpenInterestData {
  symbol: string;
  exchange: ExchangeName;
  timestamp: string;
  openInterest: number;
  openInterestUsd?: number;
}

export interface Ticker24h {
  symbol: string;
  exchange: ExchangeName;
  marketType: MarketType;
  timestamp: string;
  baseVolume: number | null;
  quoteVolume: number | null;
  lastPrice: number | null;
}

export interface MarkPriceData {
  symbol: string;
  exchange: ExchangeName;
  timestamp: string;
  markPrice: number | null;
}

export interface IndexPriceData {
  symbol: string;
  exchange: ExchangeName;
  timestamp: string;
  indexPrice: number | null;
}

export interface VenueCoverage {
  exchange: ExchangeName;
  marketType: MarketType;
  symbol: string;
  supportsCandles: boolean;
  supportsL2: boolean;
  supportsTrades: boolean;
  supportsTicker24h: boolean;
  supportsFunding: boolean;
  supportsOpenInterest: boolean;
  supportsMarkPrice: boolean;
  supportsIndexPrice: boolean;
  supportsLiquidations: boolean;
  authRequired: boolean;
  status: VenueCoverageStatus;
  missingFields: string[];
  notes: string[];
}

export interface WsVenueCapability {
  exchange: ExchangeName;
  marketType: MarketType;
  publicWebSocketEndpoint: string;
  restBaseEndpoint: string;
  supportsPublicWebSocket: boolean;
  websocketChannels: {
    book: string[];
    trades: string[];
    ticker: string[];
    funding: string[];
    openInterest: string[];
    markPrice: string[];
    indexPrice: string[];
  };
  restFallbackEndpoints: {
    book: string[];
    trades: string[];
    ticker: string[];
    funding: string[];
    openInterest: string[];
    markPrice: string[];
    indexPrice: string[];
  };
  heartbeat: {
    mode: "server_ping" | "client_ping" | "channel" | "json_rpc" | "none";
    intervalMs: number | null;
    timeoutMs: number | null;
    pingPayload?: string | Record<string, unknown>;
    expectedPongPayload?: string | Record<string, unknown>;
    notes: string[];
  };
  sequencing: {
    supportsSequence: boolean;
    supportsChecksum: boolean;
    sequenceFields: string[];
    checksumAlgorithm: "crc32" | "exchange_specific" | null;
    gapRecoveryNotes: string[];
  };
  limits: {
    connectionLimit: string | null;
    subscriptionLimit: string | null;
    messageLimit: string | null;
    restRateLimit: string | null;
    notes: string[];
  };
  reconnect: {
    requiresRestSnapshot: boolean;
    recoveryTriggers: string[];
    recoveryPlan: string[];
  };
  sourceDocs: string[];
  notes: string[];
}

export interface WsSubscriptionSpec {
  id: string;
  exchange: ExchangeName;
  marketType: MarketType;
  symbol: string;
  venueSymbol: string;
  endpoint: string;
  routeCategory?: "PUBLIC" | "MARKET" | "PRIVATE";
  channelType: "book" | "trades" | "ticker" | "funding" | "openInterest" | "markPrice" | "indexPrice";
  channelName: string;
  subscriptionKey: string;
  payload: string | Record<string, unknown> | null;
  depth: number | null;
  updateIntervalMs: number | null;
  requiresRestBootstrap: boolean;
  restBootstrapEndpoint: string | null;
  priority: "primary" | "secondary" | "optional";
  enabled: boolean;
  notes: string[];
}

export interface NormalizedBookEvent {
  exchange: ExchangeName;
  marketType: MarketType;
  symbol: string;
  venueSymbol: string;
  source: "websocket" | "rest";
  eventType: "snapshot" | "delta";
  timestamp: string;
  receivedAt: string;
  bids: L2Level[];
  asks: L2Level[];
  firstSequence: string | number | null;
  sequence: string | number | null;
  previousSequence: string | number | null;
  checksum: string | number | null;
  rawChannel: string | null;
  isBootstrap: boolean;
  isRecovery: boolean;
}

export interface NormalizedTradeEvent {
  exchange: ExchangeName;
  marketType: MarketType;
  symbol: string;
  venueSymbol: string;
  source: "websocket" | "rest";
  timestamp: string;
  receivedAt: string;
  tradeId: string | null;
  sequence: string | number | null;
  side: "buy" | "sell";
  price: number;
  size: number;
  rawChannel: string | null;
  isLiquidation?: boolean;
  isBlockTrade?: boolean;
}

export interface OrderBookQualitySnapshot {
  exchange: ExchangeName;
  marketType: MarketType;
  symbol: string;
  timestamp: string;
  status: "healthy" | "recovering" | "degraded" | "stale" | "unavailable";
  bestBid: number | null;
  bestAsk: number | null;
  midPrice: number | null;
  spreadBps: number | null;
  bidLevels: number;
  askLevels: number;
  sequence: string | number | null;
  previousSequence: string | number | null;
  checksum: string | number | null;
  checksumValid: boolean | null;
  sequenceGap: boolean;
  crossedBook: boolean;
  staleMs: number;
  lastEventAt: string | null;
  lastRestSnapshotAt: string | null;
  lastRecoveryAt: string | null;
  recoveryCount: number;
  droppedEventCount: number;
  reasonCodes: string[];
  notes: string[];
}

export interface VenueDataQualitySnapshot {
  exchange: ExchangeName;
  marketType: MarketType;
  timestamp: string;
  status: "healthy" | "recovering" | "degraded" | "stale" | "unavailable";
  source: ApiSource;
  symbols: string[];
  websocketConnected: boolean;
  connectionState: "connecting" | "subscribing" | "open" | "recovering" | "degraded" | "closed" | "unavailable";
  activeSubscriptions: number;
  expectedSubscriptions: number;
  lastHeartbeatAt: string | null;
  heartbeatAgeMs: number | null;
  latestBookAt: string | null;
  latestTradeAt: string | null;
  latestTickerAt: string | null;
  latestFundingAt: string | null;
  latestOpenInterestAt: string | null;
  reconnectCount: number;
  restRecoveryCount: number;
  rateLimited: boolean;
  missingFields: VenueFieldName[];
  bookQuality: OrderBookQualitySnapshot[];
  warnings: string[];
  notes: string[];
}

export interface MicrostructureSignalCandidate {
  id: string;
  symbol: string;
  marketType: MarketType;
  scope: "venue" | "global";
  exchange: ExchangeName | null;
  timestamp: string;
  signalType:
    | "liquidity_thinning"
    | "depth_erosion"
    | "spread_widening"
    | "trade_imbalance"
    | "funding_pressure"
    | "open_interest_build"
    | "mark_index_dislocation"
    | "cross_venue_divergence"
    | "volatility_breakout"
    | "other";
  direction: "up" | "down" | "neutral" | "mixed" | "unknown";
  confidenceScore: number;
  strength: "low" | "medium" | "high";
  timeHorizon: "seconds" | "minutes" | "hours" | "unknown";
  supportingFeatureNames: string[];
  dataQualitySnapshotRef: {
    snapshotId?: string;
    exchange: ExchangeName | "global";
    marketType: MarketType;
    symbol: string | null;
    timestamp: string;
    status: OrderBookQualitySnapshot["status"] | VenueDataQualitySnapshot["status"];
    confidenceScore: number;
  };
  reasonCodes: string[];
  notes: string[];
}

export interface LiquiditySeekingHypothesis {
  id: string;
  symbol: string;
  marketType: MarketType;
  createdAt: string;
  updatedAt: string;
  status: "candidate" | "watching" | "rejected" | "confirmed_by_later_price_action";
  confidenceScore: number;
  hypothesisStatement: string;
  supportingSignals: MicrostructureSignalCandidate[];
  invalidationReason: string | null;
  dataQualitySnapshotRef: {
    snapshotId?: string;
    exchange: ExchangeName | "global";
    marketType: MarketType;
    symbol: string | null;
    timestamp: string;
    status: OrderBookQualitySnapshot["status"] | VenueDataQualitySnapshot["status"];
    confidenceScore: number;
  };
  laterPriceActionEvidence?: {
    observedAt: string;
    lookaheadWindowMs: number;
    priceMoveBps: number;
    outcome: "supports" | "contradicts" | "inconclusive";
  };
  notes: string[];
}

export interface RequestPolicyMetadata {
  attemptCount: number;
  finalStatus: number | null;
  latencyMs: number;
  rateLimited: boolean;
  backoffMsTotal: number;
  errorClassification: RequestErrorClassification | null;
}

export interface FieldVerificationResult {
  exchange: ExchangeName;
  symbol: string;
  marketType: MarketType;
  field: VenueFieldName;
  status: FieldVerificationStatus;
  latencyMs: number;
  rowCount?: number;
  valueSample?: string | number | boolean | null;
  latestTimestamp?: string | null;
  missingFields: string[];
  error: string | null;
  evidence: string[];
  checkedAt: string;
  round: number;
  request: RequestPolicyMetadata;
}

export interface VenueFieldPromotion {
  exchange: ExchangeName;
  marketType: MarketType;
  field: VenueFieldName;
  previousStatus: FieldVerificationStatus;
  nextStatus: FieldVerificationStatus;
  reason: string;
  evidenceCount: number;
  failureCount: number;
  notes: string[];
}

export interface FieldVerificationStatusCounts {
  verified: number;
  partial: number;
  unavailable: number;
  auth_required: number;
  unsupported: number;
  rate_limited: number;
  failed: number;
}

export interface FieldVerificationReport {
  timestamp: string;
  source: ApiSource;
  symbols: string[];
  exchanges: ExchangeName[];
  results: FieldVerificationResult[];
  promotions: VenueFieldPromotion[];
  summary: FieldVerificationStatusCounts & {
    byExchange: Record<string, FieldVerificationStatusCounts>;
    byField: Record<string, FieldVerificationStatusCounts>;
    reportPath?: string;
  };
}
export interface ExchangeFeatureVector {
  symbol: string;
  exchange: ExchangeName;
  timestamp: string;
  mid_price: number;
  best_bid: number;
  best_ask: number;
  spread: number;
  spread_bps: number;
  return_1m: number;
  return_5m: number;
  volatility_5m: number;
  bid_depth_1bps: number;
  ask_depth_1bps: number;
  bid_depth_5bps: number;
  ask_depth_5bps: number;
  bid_depth_10bps: number;
  ask_depth_10bps: number;
  total_depth_5bps: number;
  depth_imbalance: number;
  depth_erosion_1m: number;
  depth_erosion_5m: number;
  spread_drift_1m: number;
  spread_drift_5m: number;
  trade_buy_volume_1m: number;
  trade_sell_volume_1m: number;
  trade_imbalance_1m: number;
  large_trade_count_1m: number;
  funding_rate: number | null;
  funding_zscore: number | null;
  open_interest: number | null;
  oi_change_5m: number | null;
  oi_change_1h: number | null;
  mark_index_deviation_bps: number | null;
}

export interface GlobalMicrostructureState {
  symbol: string;
  timestamp: string;
  global_mid_price: number;
  weighted_mid_price: number;
  cross_exchange_spread_bps: number;
  exchange_premium_discount: Record<ExchangeName, number | null>;
  global_depth_5bps: number;
  global_depth_10bps: number;
  global_depth_erosion: number;
  global_trade_imbalance: number;
  global_oi_change: number | null;
  global_funding_pressure: number | null;
}

export interface VenueStateInput {
  exchange: ExchangeName;
  symbol: string;
  marketType: MarketType;
  timestamp: string;
  status: VenueCoverageStatus;
  source: ApiSource;
  midPrice: number | null;
  return1m: number | null;
  return5m: number | null;
  spreadBps: number | null;
  depth5bps: number | null;
  tradeImbalance: number | null;
  fundingRate: number | null;
  oiChange: number | null;
  openInterest: number | null;
  baseVolume24h: number | null;
  quoteVolume24h: number | null;
  reliabilityScore: number;
  missingFields: string[];
  notes: string[];
}

export interface VenueWeight {
  exchange: ExchangeName;
  symbol: string;
  marketType: MarketType;
  method: WeightingMethod;
  rawWeight: number;
  normalizedWeight: number;
  reliabilityScore: number;
  reason: string;
}

export interface GlobalWeightedState {
  symbol: string;
  marketType: MarketType;
  timestamp: string;
  method: WeightingMethod;
  venuesIncluded: ExchangeName[];
  venuesExcluded: Array<{ exchange: ExchangeName; reason: string }>;
  weights: VenueWeight[];
  weightedMidPrice: number | null;
  weightedReturn1m: number | null;
  weightedReturn5m: number | null;
  weightedSpreadBps: number | null;
  weightedDepth5bps: number | null;
  weightedTradeImbalance: number | null;
  weightedFundingRate: number | null;
  weightedOiChange: number | null;
  crossVenueDispersionBps: number | null;
  dominantVenue: ExchangeName | null;
  dataCoverageRatio: number;
  globalDirection: "up" | "down" | "neutral" | "mixed" | "unavailable";
  explanation: string[];
}

export type PromotionRecommendationStatus =
  | "promote_to_verified_candidate"
  | "keep_partial"
  | "keep_unavailable"
  | "needs_longer_canary"
  | "remove_or_disable";

export interface PromotionEvidenceRecommendation {
  scope: "field" | "venue" | "global_state";
  exchange?: ExchangeName;
  symbol?: string;
  marketType?: MarketType;
  field?: VenueFieldName;
  method?: WeightingMethod;
  status: PromotionRecommendationStatus;
  reason: string;
}

export interface FieldEvidence {
  exchange: ExchangeName;
  symbol: string;
  marketType: MarketType;
  field: VenueFieldName;
  successRate: number;
  status: PromotionRecommendationStatus;
  missingFields: string[];
  staleFields: string[];
  latencyP95Ms: number | null;
  critical: boolean;
  rateLimitEvents: number;
}

export interface VenueEvidence {
  exchange: ExchangeName;
  marketType: MarketType;
  successRate: number;
  fieldSuccessRate: number;
  criticalFailureRate: number;
  latencyP95Ms: number | null;
  rateLimitEvents: number;
  retryCount: number;
  status: PromotionRecommendationStatus;
  reason: string;
}

export interface GlobalStateEvidence {
  symbol: string;
  marketType: MarketType;
  method: WeightingMethod;
  availabilityRate: number;
  roundsAvailable: number;
  dominantVenueDistribution: Record<string, number>;
  dispersionP95Bps: number | null;
  status: PromotionRecommendationStatus;
  reason: string;
}

export interface PromotionEvidenceReport {
  timestamp: string;
  source: ApiSource;
  runDuration: {
    seconds: number;
    hours: number;
    startedAt: string | null;
    endedAt: string | null;
  };
  symbols: string[];
  venues: ExchangeName[];
  fieldEvidence: FieldEvidence[];
  venueEvidence: VenueEvidence[];
  globalStateEvidence: GlobalStateEvidence[];
  recommendations: PromotionEvidenceRecommendation[];
  warnings: string[];
}
export interface RiskScore {
  score: number;
  regime: Regime;
  explanation: string[];
  contributingFeatures: string[];
}

export interface Alert {
  id: string;
  timestamp: string;
  symbol: string;
  type: "liquidity" | "funding" | "oi" | "divergence" | "volatility" | "storage";
  severity: "info" | "warning" | "critical";
  explanation: string;
  contributingFeatures: string[];
}

export interface ExchangeHealth {
  exchange: ExchangeName;
  status: "ok" | "degraded" | "down" | "planned";
  latestUpdateTime: string | null;
  latencyMs: number | null;
  missingFields: string[];
  fallbackStatus: ApiSource;
  errorMessage: string | null;
}

export interface StorageProfile {
  raw_bytes_per_day_estimate: number;
  compressed_bytes_per_day_estimate: number;
  rows_per_day: number;
  rows_per_symbol: Record<string, number>;
  rows_per_exchange: Record<string, number>;
  compression_ratio: number;
  estimated_gb_per_month: number;
  estimated_tb_per_year: number;
  current_local_usage_gb: number;
  days_until_storage_full: number | null;
  max_local_storage_gb: number;
  hard_local_storage_gb: number;
  storage_guard_state: "ok" | "soft" | "hard";
  storage_warning: boolean;
}

export interface DashboardOverviewRow {
  symbol: string;
  price: number;
  change_1m: number;
  change_5m: number;
  risk: RiskScore;
  funding: number | null;
  oi_change: number | null;
  global_depth: number;
  spread_bps: number;
  alert_status: "none" | "active" | "critical";
  data_source: ApiSource;
}

export interface SymbolDetail {
  symbol: string;
  candles: Candle[];
  riskSeries: Array<{ timestamp: string; score: number }>;
  depthErosionSeries: Array<{ timestamp: string; value: number }>;
  fundingOiSeries: Array<{ timestamp: string; funding: number | null; openInterest: number | null }>;
  premiumDiscount: Array<{ exchange: ExchangeName; premiumDiscountBps: number | null }>;
  exchangeLiquidity: ExchangeFeatureVector[];
  alerts: Alert[];
}

export const VENUES = ["binance", "hyperliquid", "okx", "bybit", "bitget", "deribit"] as const;
export const SYMBOLS = ["BTC", "ETH"] as const;
export type Venue = (typeof VENUES)[number];
export type SymbolName = (typeof SYMBOLS)[number];
export type PublicMarketType = "spot" | "perp";
export type QualityState = "HEALTHY" | "DEGRADED" | "BLOCKED";
export type MeasurementState = "MEASURED_ZERO" | "MEASURED_VALUE" | "NOT_INSTRUMENTED" | "NOT_APPLICABLE" | "UNAVAILABLE" | "UNKNOWN";
export type SourceContinuityCapability =
  | "NATIVE_CONTIGUOUS_SEQUENCE"
  | "NATIVE_MONOTONIC_SEQUENCE_WITH_DOCUMENTED_GAPS"
  | "TRANSPORT_SESSION_CONTINUITY"
  | "EVENT_ID_CONTINUITY"
  | "NOT_APPLICABLE"
  | "UNAVAILABLE";

export interface InstrumentedCounter {
  state: MeasurementState;
  value: number | null;
  evidence_id?: string | null;
}

export interface NormalizedPublicTrade {
  schema_version: "workstation-normalized-public-trade-v1";
  venue: Venue;
  market_type: PublicMarketType;
  symbol: string;
  instrument_id: string;
  source: "websocket" | "rest";
  source_channel: string;
  source_event_key: string;
  source_sequence?: number;
  source_ordinal?: number;
  exchange_event_time: string;
  received_time: string;
  available_time: string;
  timing_provenance: "OBSERVED_LIVE";
  side: "buy" | "sell";
  price: number;
  size: number;
}

export type SourceFamily = "option_trade" | "option_instrument" | "option_state" | "market_state";

export interface SourceFact {
  schema_version: "workstation-source-fact-v2";
  source_family: SourceFamily;
  venue: "deribit" | "hyperliquid";
  symbol: "BTC" | "ETH";
  instrument_id: string;
  source: "websocket" | "rest";
  source_channel: string;
  source_event_key: string;
  received_time: string;
  available_time: string;
  snapshot_id?: string;
  native_event_time?: string;
  underlying?: string;
  expiry_time?: string;
  strike?: number;
  option_type?: "call" | "put";
  price?: number;
  amount?: number;
  direction?: "buy" | "sell";
  trade_id?: string;
  trade_sequence?: number;
  creation_time?: string;
  active?: boolean;
  instrument_state?: string;
  settlement_period?: string;
  settlement_currency?: string;
  open_interest?: number;
  mark_iv?: number;
  mark_price?: number;
  underlying_price?: number;
  underlying_index?: string;
  funding?: number;
  premium?: number | null;
  oracle_price?: number;
  mark_oracle_spread?: number;
}

export type FactualRecord = NormalizedPublicTrade | SourceFact;

export interface Lane {
  venue: Venue;
  market_type: PublicMarketType;
  symbol: string;
  observation_kind: "TRADE";
}

export interface WatermarkState {
  lane_id: string;
  observed_watermark: string | null;
  normalized_watermark: string | null;
  landed_watermark: string | null;
  verified_watermark: string | null;
  source_sequence_watermark: number | null;
  quality: QualityState;
  quality_window_started_at: string | null;
  diagnostics: {
    connection_downtime_ms: number;
    source_gaps: number;
    sequence_gaps: number;
    sequence_regressions: number;
    duplicate_sequences: number;
    transport_interruptions: number;
    duplicates: number;
    conflicts: number;
    rejected_invalid_events: number;
    exchange_clock_ahead_events: number;
    unique_late_events: number;
    watermark_regression_attempts: number;
    landing_lag_ms: number;
    spool_backlog_bytes: number;
  };
  instrumentation: Record<string, InstrumentedCounter>;
  continuity: {
    source_channel: string;
    capability: SourceContinuityCapability;
    completeness_rule: string;
    evidence_eligibility: "REQUIRED" | "ALLOWED_NOT_APPLICABLE" | "INELIGIBLE";
    proof_state: "PROVEN" | "FAILED" | "UNAVAILABLE" | "NOT_APPLICABLE";
    evidence_id: string;
  };
  evidence_window: {
    evidence_window_id: string;
    start: string;
    end: string;
    baseline_activated_at: string;
    baseline_identity: string;
    baseline_diagnostics: WatermarkState["diagnostics"];
    window_diagnostics: WatermarkState["diagnostics"];
    baseline_source_sequence_watermark: number | null;
    baseline_observed_watermark: string | null;
    continuity_policy_identity: string;
    evidence_id: string;
  } | null;
}

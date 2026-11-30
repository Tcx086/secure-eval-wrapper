import type { ApiSource } from "@oml/contracts";
import type { ExchangeName, MarketType, OrderBookQualitySnapshot, VenueDataQualitySnapshot, VenueFieldName, WsSubscriptionSpec } from "@oml/shared";

type SubscriptionCountInput = number | readonly WsSubscriptionSpec[];

export interface BuildVenueDataQualitySnapshotInput {
  exchange: ExchangeName;
  marketType: MarketType;
  symbols?: readonly string[];
  timestamp?: string;
  source?: ApiSource;
  websocketConnected?: boolean;
  connectionState: VenueDataQualitySnapshot["connectionState"];
  activeSubscriptions: SubscriptionCountInput;
  expectedSubscriptions: SubscriptionCountInput;
  lastHeartbeatAt?: string | null;
  heartbeatTimeoutMs?: number;
  latestBookAt?: string | null;
  latestTradeAt?: string | null;
  latestTickerAt?: string | null;
  latestFundingAt?: string | null;
  latestOpenInterestAt?: string | null;
  reconnectCount?: number;
  restRecoveryCount?: number;
  rateLimited?: boolean;
  missingFields?: readonly VenueFieldName[];
  bookQuality?: readonly OrderBookQualitySnapshot[];
  warnings?: readonly string[];
  notes?: readonly string[];
  nowMs?: number;
}

const defaultHeartbeatTimeoutMs = 60_000;

export function buildVenueDataQualitySnapshot(input: BuildVenueDataQualitySnapshotInput): VenueDataQualitySnapshot {
  const nowMs = input.nowMs ?? Date.now();
  const timestamp = input.timestamp ?? new Date(nowMs).toISOString();
  const activeSubscriptions = subscriptionCount(input.activeSubscriptions);
  const expectedSubscriptions = subscriptionCount(input.expectedSubscriptions);
  const websocketConnected = input.websocketConnected ?? ["subscribing", "open", "recovering", "degraded"].includes(input.connectionState);
  const heartbeatAgeMs = ageMs(input.lastHeartbeatAt ?? null, nowMs);
  const generatedWarnings: string[] = [];
  const bookQuality = [...(input.bookQuality ?? [])];
  const symbols = input.symbols ? [...input.symbols] : [...new Set(bookQuality.map((book) => book.symbol))];
  const missingFields = [...(input.missingFields ?? [])];
  const heartbeatStale = heartbeatAgeMs !== null && heartbeatAgeMs > (input.heartbeatTimeoutMs ?? defaultHeartbeatTimeoutMs);

  if (activeSubscriptions < expectedSubscriptions) {
    generatedWarnings.push(`active subscriptions ${activeSubscriptions} below expected ${expectedSubscriptions}`);
  }
  if (heartbeatStale) {
    generatedWarnings.push("heartbeat age exceeded freshness budget");
  }
  if (missingFields.length > 0) {
    generatedWarnings.push(`missing required fields: ${missingFields.join(",")}`);
  }
  const missingBookSymbols = symbols.filter((symbol) => !bookQuality.some((book) => book.symbol === symbol));
  if (missingBookSymbols.length > 0) {
    generatedWarnings.push(`missing book quality for ${missingBookSymbols.join(",")}`);
  }

  const warnings = [...generatedWarnings, ...(input.warnings ?? [])];
  const status = rollupStatus({
    connectionState: input.connectionState,
    websocketConnected,
    activeSubscriptions,
    expectedSubscriptions,
    heartbeatStale,
    reconnectCount: input.reconnectCount ?? 0,
    restRecoveryCount: input.restRecoveryCount ?? 0,
    rateLimited: input.rateLimited ?? false,
    missingFields,
    bookQuality,
    warnings
  });

  return {
    exchange: input.exchange,
    marketType: input.marketType,
    timestamp,
    status,
    source: input.source ?? (status === "unavailable" ? "unavailable" : "live"),
    symbols,
    websocketConnected,
    connectionState: input.connectionState,
    activeSubscriptions,
    expectedSubscriptions,
    lastHeartbeatAt: input.lastHeartbeatAt ?? null,
    heartbeatAgeMs,
    latestBookAt: input.latestBookAt ?? latestBookTimestamp(bookQuality),
    latestTradeAt: input.latestTradeAt ?? null,
    latestTickerAt: input.latestTickerAt ?? null,
    latestFundingAt: input.latestFundingAt ?? null,
    latestOpenInterestAt: input.latestOpenInterestAt ?? null,
    reconnectCount: input.reconnectCount ?? 0,
    restRecoveryCount: input.restRecoveryCount ?? 0,
    rateLimited: input.rateLimited ?? false,
    missingFields,
    bookQuality,
    warnings,
    notes: [...(input.notes ?? [])]
  };
}

function subscriptionCount(input: SubscriptionCountInput): number {
  if (typeof input === "number") return input;
  return input.filter((subscription) => subscription.enabled).length;
}

function ageMs(value: string | null, nowMs: number) {
  if (value === null) return null;
  const parsed = Date.parse(value);
  return Number.isNaN(parsed) ? null : Math.max(0, nowMs - parsed);
}

function latestBookTimestamp(bookQuality: readonly OrderBookQualitySnapshot[]) {
  const latest = bookQuality
    .map((book) => book.lastEventAt)
    .filter((value): value is string => value !== null)
    .sort((left, right) => Date.parse(right) - Date.parse(left))[0];
  return latest ?? null;
}

function rollupStatus(input: {
  connectionState: VenueDataQualitySnapshot["connectionState"];
  websocketConnected: boolean;
  activeSubscriptions: number;
  expectedSubscriptions: number;
  heartbeatStale: boolean;
  reconnectCount: number;
  restRecoveryCount: number;
  rateLimited: boolean;
  missingFields: VenueFieldName[];
  bookQuality: readonly OrderBookQualitySnapshot[];
  warnings: readonly string[];
}): VenueDataQualitySnapshot["status"] {
  if (input.connectionState === "unavailable" || (!input.websocketConnected && input.expectedSubscriptions > 0 && input.connectionState !== "recovering")) {
    return "unavailable";
  }

  if (input.heartbeatStale || input.bookQuality.some((book) => book.status === "stale")) {
    return "stale";
  }

  if (input.connectionState === "recovering" || input.bookQuality.some((book) => book.status === "recovering") || input.restRecoveryCount > 0) {
    return "recovering";
  }

  if (
    input.connectionState === "degraded" ||
    input.activeSubscriptions < input.expectedSubscriptions ||
    input.rateLimited ||
    input.missingFields.length > 0 ||
    input.warnings.length > 0 ||
    input.bookQuality.some((book) => book.status === "degraded" || book.status === "unavailable")
  ) {
    return "degraded";
  }

  return "healthy";
}

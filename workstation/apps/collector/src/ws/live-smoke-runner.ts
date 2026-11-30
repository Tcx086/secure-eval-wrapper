import { continuousDeadline } from "../continuous-deadline";
import { normalizationRejection } from "./normalization-rejection";
import { ConnectionEvidence, DisconnectPatterns, redactConnectionDiagnostic } from "./connection-evidence";
import type {
  ExchangeName,
  MarketType,
  NormalizedBookEvent,
  NormalizedTradeEvent,
  OrderBookQualitySnapshot,
  VenueDataQualitySnapshot,
  WsSubscriptionSpec
} from "@oml/shared";
import { randomUUID } from "node:crypto";
import { isIP } from "node:net";
import WebSocket from "ws";
import { normalizeBinanceDepthUpdate, normalizeBinanceTrade } from "./binance-normalizer";
import { normalizeBitgetBook, normalizeBitgetTrades } from "./bitget-normalizer";
import { normalizeBybitOrderBook, normalizeBybitTrades } from "./bybit-normalizer";
import {
  applyBinanceRestSnapshotAndBufferedDeltas,
  applyOrBufferBinanceDepthDelta,
  createBinanceBootstrapBookState,
  normalizeBinanceRestDepthSnapshot,
  type BinanceBootstrapBookState,
  type BinanceBufferedAlignmentResult
} from "./binance-rest-bootstrap";
import { buildVenueDataQualitySnapshot } from "./data-quality";
import { normalizeDeribitBook, normalizeDeribitTrades } from "./deribit-normalizer";
import { normalizeHyperliquidL2Book, normalizeHyperliquidTrades } from "./hyperliquid-normalizer";
import { normalizeOkxBook, normalizeOkxTrades } from "./okx-normalizer";
import { LocalOrderBookBuilder } from "./order-book-builder";
import { buildWsSubscriptions } from "./subscription-planner";
import { DERIBIT_HEARTBEAT_INTERVAL_SECONDS, HYPERLIQUID_PERP_WS_CAPABILITY, getWsVenueCapability } from "./ws-capabilities";
import type { L2LiveCanaryReport, L2LiveCanaryTransport } from "./l2/live-canary";
import type { L2Venue } from "./l2/types";

export type WsLiveSmokeVenue = "binance" | "hyperliquid" | "okx" | "bybit" | "bitget" | "deribit";
export type WsLiveSmokeStopReason = "max_runtime_reached" | "max_message_count_reached" | "connection_error" | "user_interrupt" | "all_connections_closed" | "source_continuity_failed";

export const DEFAULT_WS_LIVE_SMOKE_RUNTIME_MS = 20_000;
export const HARD_MAX_WS_LIVE_SMOKE_RUNTIME_MS = 120_000;
export const DEFAULT_WS_LIVE_SMOKE_MAX_MESSAGES = 200;
export const DEFAULT_WS_LIVE_SMOKE_SYMBOLS = ["BTC", "ETH"] as const;
export const DEFAULT_WS_LIVE_SMOKE_VENUES = ["binance", "hyperliquid", "okx", "bybit", "bitget", "deribit"] as const;
const DERIBIT_SET_HEARTBEAT_REQUEST_ID = "deribit-session-set-heartbeat";
const DERIBIT_TEST_REQUEST_ID_PREFIX = "deribit-session-test-";

export interface LiveWebSocketLike {
  on(event: string, listener: (...args: unknown[]) => void): unknown;
  send(data: string): void;
  close(code?: number, reason?: string): void;
  terminate?: () => void;
  ping?: () => void;
  readyState?: number;
}

export type WebSocketFactory = (url: string, venue: WsLiveSmokeVenue) => LiveWebSocketLike;
export type RestJsonFetcher = (url: string) => Promise<unknown>;

export interface AvailableNormalizedTrade {
  event: NormalizedTradeEvent;
  availableAt: string;
}

export type NormalizedTradeSink = (trade: AvailableNormalizedTrade) => void;

export type WsSessionDiagnosticSink = (event: Record<string, unknown>) => void;

export interface WsLiveSmokeOptions {
  venues?: readonly WsLiveSmokeVenue[];
  symbols?: readonly string[];
  marketType?: "spot" | "perp";
  maxRuntimeMs?: number;
  captureDeadlineMs?: number;
  deadlineSignal?: AbortSignal;
  maxMessages?: number;
  socketFactory?: WebSocketFactory;
  restFetcher?: RestJsonFetcher;
  signal?: AbortSignal;
  now?: () => number;
  closeGraceMs?: number;
  /** Emits only successfully normalized public trade events; raw frames are never forwarded. */
  normalizedTradeSink?: NormalizedTradeSink;
  /** Internal boundary for an exact, runtime-owned operational session. */
  operationalSession?: boolean;
  /** Subscribe only to the normalized trade channel for each requested symbol. */
  tradeOnly?: boolean;
  /** Subscribe only to public order-book channels. */
  booksOnly?: boolean;
  /** Optional exact L2 kernel adapter sharing this bounded socket lifecycle. */
  l2Canary?: L2LiveCanaryTransport;
  /** Diagnostic-only worker attempt supplied by the owning Runtime. */
  attempt?: number;
  diagnosticSink?: WsSessionDiagnosticSink;
  sourceSilenceMs?: Partial<Record<WsLiveSmokeVenue, number>>;
  reconnectRandom?: () => number;
}

export interface WsLiveSmokeGuardrails {
  confirmEnvRequired: "CONFIRM_WS_LIVE_SMOKE=YES";
  ciOverrideRequired: "ALLOW_WS_SMOKE_IN_CI=YES";
  defaultMaxRuntimeMs: number;
  hardMaxRuntimeMs: number;
  maxRuntimeMs: number;
  maxMessages: number;
  defaultSymbols: readonly string[];
  defaultVenues: readonly WsLiveSmokeVenue[];
  allowedVenues: readonly WsLiveSmokeVenue[];
  privateApis: false;
  accountStreams: false;
  restBootstrap: boolean;
  rawPayloadPersistence: false;
  longRunningCollector: boolean;
}

export interface WsLiveSmokeVenueReport {
  exchange: WsLiveSmokeVenue;
  marketType: MarketType;
  symbols: string[];
  connected: boolean;
  connectionErrors: string[];
  subscribeAcks: number;
  subscriptionChannelsSent: string[];
  subscriptionChannelsAcknowledged: string[];
  subscriptionErrors: number;
  transportInterruptions: number;
  messagesReceived: number;
  bookMessagesNormalized: number;
  tradeMessagesNormalized: number;
  normalizationErrors: number;
  sequenceGaps: number;
  crossedBooks: number;
  staleBooks: number;
  reconnects: number;
  restBootstrapRequests: number;
  restBootstrapSucceeded: number;
  restBootstrapFailed: number;
  bootstrapBufferedDeltas: number;
  bootstrapDroppedDeltas: number;
  bootstrapAlignedDeltas: number;
  bootstrapAlignmentFailures: number;
  finalBookQuality: OrderBookQualitySnapshot[];
  venueDataQuality: VenueDataQualitySnapshot;
  notes: string[];
}

export interface WsLiveSmokeReport {
  sourceLiveAtStop?: string[];
  startedAt: string;
  finishedAt: string;
  durationMs: number;
  requestedVenues: WsLiveSmokeVenue[];
  requestedSymbols: string[];
  stopReason: WsLiveSmokeStopReason;
  guardrails: WsLiveSmokeGuardrails;
  venues: WsLiveSmokeVenueReport[];
  l2Canary?: L2LiveCanaryReport | null;
}

export interface MutableVenueSmokeState {
  exchange: WsLiveSmokeVenue;
  marketType: MarketType;
  symbols: string[];
  subscriptions: WsSubscriptionSpec[];
  builder: LocalOrderBookBuilder;
  connected: boolean;
  closed: boolean;
  connectionErrors: string[];
  subscribeAcks: number;
  subscriptionChannelsSent: string[];
  subscriptionChannelsAcknowledged: string[];
  subscriptionErrors: number;
  transportInterruptions: number;
  messagesReceived: number;
  bookMessagesNormalized: number;
  tradeMessagesNormalized: number;
  normalizationErrors: number;
  sequenceGaps: number;
  crossedBooks: number;
  staleBooks: number;
  reconnects: number;
  restBootstrapRequests: number;
  restBootstrapSucceeded: number;
  restBootstrapFailed: number;
  bootstrapBufferedDeltas: number;
  bootstrapDroppedDeltas: number;
  bootstrapAlignedDeltas: number;
  bootstrapAlignmentFailures: number;
  binanceBootstrapBySymbol: Map<string, BinanceBootstrapBookState> | null;
  latestBookAt: string | null;
  latestTradeAt: string | null;
  latestTickerAt: string | null;
  lastHeartbeatAt: string | null;
  notes: string[];
}

interface ActiveSocket {
  evidence: ConnectionEvidence;
  acknowledgedChannels: Set<string>;
  attemptStartedAtMs: number;
  retired: boolean;
  attempt: number;
  lastReceivedAt: number | null;
  pingSentAt: number | null;
  lastPingAt: number | null;
  lastError: string | null;
  socket: LiveWebSocketLike;
  state: MutableVenueSmokeState;
  subscriptions: readonly WsSubscriptionSpec[];
  cycleId: string;
  worker: string;
  openedAtMs: number | null;
  closeRequestedReason: string | null;
  firstFactLanes: Set<string>;
  lastFacts: Map<string, Record<string, unknown>>;
  diagnosticSink: WsSessionDiagnosticSink | undefined;
  closed: boolean;
  heartbeatTimer: NodeJS.Timeout | null;
  deribitHeartbeatCount: number;
  deribitTestRequestCount: number;
  deribitTestResponsesSent: number;
  lastDeribitHeartbeatAt: string | null;
  lastDeribitTestRequestAt: string | null;
  lastDeribitTestResponseAt: string | null;
  l2Disconnected: boolean;
}

type RecordLike = Record<string, unknown>;

export function clampWsLiveSmokeRuntimeMs(value: number | undefined): number {
  if (value === undefined || !Number.isFinite(value) || value <= 0) {
    return DEFAULT_WS_LIVE_SMOKE_RUNTIME_MS;
  }
  return Math.min(Math.floor(value), HARD_MAX_WS_LIVE_SMOKE_RUNTIME_MS);
}

export async function runWsLiveSmoke(options: WsLiveSmokeOptions = {}): Promise<WsLiveSmokeReport> {
  if (options.booksOnly && options.tradeOnly) throw new Error("booksOnly and tradeOnly cannot both be enabled");
  const now = options.now ?? Date.now;
  const startedMs = now();
  const startedAt = new Date(startedMs).toISOString();
  const renewable = options.operationalSession ? continuousDeadline() : undefined;
  const maxRuntimeMs = options.operationalSession
    ? normalizeOperationalRuntimeMs(options.maxRuntimeMs)
    : clampWsLiveSmokeRuntimeMs(options.maxRuntimeMs);
  const captureDeadline = options.captureDeadlineMs;
  if (captureDeadline !== undefined && (!options.operationalSession || !Number.isSafeInteger(captureDeadline)
    || captureDeadline <= startedMs || captureDeadline > startedMs + maxRuntimeMs)) throw new Error("INVALID_CANARY_CAPTURE_WINDOW");
  const maxMessages = options.operationalSession
    ? normalizeOperationalMaxMessages(options.maxMessages)
    : normalizeMaxMessages(options.maxMessages);
  const requestedVenues = normalizeRequestedVenues(options.venues);
  const requestedSymbols = normalizeRequestedSymbols(options.symbols);
  const marketType = options.marketType ?? "perp";
  const states = requestedVenues.map((venue) => createVenueState(venue, requestedSymbols, marketType, options.tradeOnly ?? false, options.booksOnly ?? false));
  const socketFactory = options.socketFactory ?? ((url) => createDefaultWebSocket(url));
  const restFetcher = options.restFetcher ?? fetchJson;
  const closeGraceMs = options.closeGraceMs ?? 250;
  const silenceConfig = options.sourceSilenceMs ?? JSON.parse(process.env.SOURCE_SILENCE_MS ?? "{}");
  for (const [venue, threshold] of Object.entries(silenceConfig)) {
    if (!DEFAULT_WS_LIVE_SMOKE_VENUES.includes(venue as WsLiveSmokeVenue) || !Number.isSafeInteger(threshold) || Number(threshold) <= 0) throw new Error("invalid SOURCE_SILENCE_MS");
  }

  return new Promise<WsLiveSmokeReport>((resolve) => {
    let finalized = false;
    let stopping = false;
    let stopReason: WsLiveSmokeStopReason = "max_runtime_reached";
    let sourceLiveAtStop: string[] = [];
    let runtimeTimer: NodeJS.Timeout | null = null;
    let plannedStop: (() => void) | undefined;
    let closeTimer: NodeJS.Timeout | null = null;
    const activeSockets: ActiveSocket[] = [];
    const reconnectTimers = new Set<NodeJS.Timeout>();
    const attempts = new Map<MutableVenueSmokeState, number>();
    const recoveryStartedAt = new Map<MutableVenueSmokeState, number>();
    const disconnectPatterns = new Map<string, DisconnectPatterns>();
    const failedRecovery = new Set<MutableVenueSmokeState>();
    const liveCycles = new Set<string>();
    let watchdog: NodeJS.Timeout | null = null;

    const finalize = () => {
      if (finalized) return;
      finalized = true;
      if (runtimeTimer) clearTimeout(runtimeTimer);
      if (plannedStop) options.deadlineSignal?.removeEventListener("abort", plannedStop);
      if (closeTimer) clearTimeout(closeTimer);
      if (watchdog) clearInterval(watchdog);
      for (const timer of reconnectTimers) clearTimeout(timer);
      reconnectTimers.clear();
      for (const active of activeSockets) {
        active.retired = true;
        if (active.heartbeatTimer) clearInterval(active.heartbeatTimer);
        disconnectL2Canary(active, options.l2Canary);
        if (!active.closed) {
          emitSocketDiagnostic(active, "WS_LOCAL_CLOSE_REQUEST", now, { reason: "SHUTDOWN_GRACE_EXPIRED", action: "terminate" });
          active.socket.terminate?.();
        }
      }
      if (options.signal) {
        options.signal.removeEventListener("abort", abortHandler);
      }

      const finishedMs = now();
      const finishedAt = new Date(finishedMs).toISOString();
      resolve({
        startedAt,
        finishedAt,
        durationMs: Math.max(0, finishedMs - startedMs),
        requestedVenues,
        requestedSymbols,
        stopReason,
        sourceLiveAtStop,
        guardrails: buildGuardrails(maxRuntimeMs, maxMessages),
        venues: states.map((state) => finalizeVenueState(state, finishedMs)),
        l2Canary: options.l2Canary?.report() ?? null
      });
    };

    const requestStop = (reason: WsLiveSmokeStopReason) => {
      if (finalized) return;
      if (!stopping) {
        stopping = true;
        stopReason = reason;
        sourceLiveAtStop = (options.l2Canary?.sourceHealth?.() ?? []).filter((lane) => lane.live).map((lane) => `${lane.venue}:${lane.symbol}`);
        for (const timer of reconnectTimers) clearTimeout(timer);
        reconnectTimers.clear();
        for (const active of activeSockets) {
          const recovery = recoveryStartedAt.get(active.state);
          if (recovery !== undefined) {
            const lanes = options.l2Canary?.sourceHealth?.().filter(lane => lane.venue === active.state.exchange);
            const recovered = options.tradeOnly ? tradeRecoveryEvidence(active) : !active.retired && lanes?.length && lanes.every(lane => lane.live && lane.currentCycleId === active.cycleId
              && lane.currentCycleLastBookFrameAt != null && now() - lane.currentCycleLastBookFrameAt < 20_000);
            emitSocketDiagnostic(active, "SOURCE_RECOVERY", now, { result: recovered ? "RECOVERED" : "FAILED", recovery_started_at: recovery, recovery_duration_ms: now() - recovery, terminal_reason: reason });
            recoveryStartedAt.delete(active.state);
          }
          closeActiveSocket(active, reason);
        }
        closeTimer = setTimeout(finalize, closeGraceMs);
      }
    };

    const maybeFinalizeFromClose = () => {
      if (options.operationalSession) return;
      if (stopping || finalized || activeSockets.length === 0) return;
      if (activeSockets.every((active) => active.closed)) {
        stopReason = "all_connections_closed";
        finalize();
      }
    };

    const onMessage = (active: ActiveSocket, message: unknown) => {
      if (finalized || stopping || active.retired || active.closed) return;
      const receivedMs = now();
      active.lastReceivedAt = receivedMs;
      active.pingSentAt = null;
      active.evidence.observe("frame");
      const receivedAt = new Date(receivedMs).toISOString();
      const state = active.state;
      if (options.l2Canary && isL2CanaryVenue(state.exchange)) {
        options.l2Canary.onRawFrame({ venue: state.exchange, cycleId: active.cycleId, receivedTime: String(receivedMs), payload: message });
      }
      if (state.exchange === "binance") {
        handleBinanceWsMessage(state, message, receivedAt, options.normalizedTradeSink, now, active);
      } else if (state.exchange === "hyperliquid") {
        handleHyperliquidWsMessage(state, message, receivedAt, options.normalizedTradeSink, now, active);
      } else if (state.exchange === "okx") {
        handleOkxWsMessage(state, message, receivedAt, options.normalizedTradeSink, now, active);
      } else if (state.exchange === "bybit") {
        handleBybitWsMessage(state, message, receivedAt, options.normalizedTradeSink, now, active);
      } else if (state.exchange === "bitget") {
        handleBitgetWsMessage(state, message, receivedAt, options.normalizedTradeSink, now, active);
      } else {
        handleDeribitWsMessage(state, message, receivedAt, options.normalizedTradeSink, now, active);
      }
      if (options.l2Canary?.sourceHealth?.().some(lane => lane.currentCycleId === active.cycleId
        && lane.currentCycleLastBookFrameAt === receivedMs && lane.live)) active.evidence.observe("market");

      const totalMessages = states.reduce((sum, venue) => sum + venue.messagesReceived, 0);
      if (totalMessages >= maxMessages) {
        requestStop("max_message_count_reached");
      }
    };

    const onError = (active: ActiveSocket, error: unknown) => {
      if (finalized || active.retired || active.closed) return;
      active.lastError = safeErrorMessage(error);
      active.state.connectionErrors.push(safeErrorMessage(error));
      emitSocketDiagnostic(active, "WS_ERROR", now, {
        error_type: error instanceof Error ? error.name : typeof error,
        error_code: errorCode(error),
        error_message: safeErrorMessage(error),
        last_facts: [...active.lastFacts.values()]
      });
      if (options.operationalSession && !stopping) reconnect(active);
      else requestStop("connection_error");
    };

    const onClose = (active: ActiveSocket, code: unknown, reason: unknown) => {
      if (active.closed) return;
      active.closed = true;
      if (!active.retired) active.state.closed = true;
      if (!options.operationalSession && !stopping && !active.retired) active.state.transportInterruptions += 1;
      if (active.heartbeatTimer) clearInterval(active.heartbeatTimer);
      disconnectL2Canary(active, options.l2Canary);
      const group = `${active.worker}:${active.subscriptions.map(s => s.subscriptionKey).join(",")}`;
      const pattern = disconnectPatterns.get(group) ?? new DisconnectPatterns(); disconnectPatterns.set(group, pattern);
      emitSocketDiagnostic(active, "WS_CLOSE", now, {
        pattern: pattern.observe(active.openedAtMs === null ? null : Math.max(0, now()-active.openedAtMs)),
        close_code: typeof code === "number" ? code : null,
        close_reason: closeReason(reason),
        was_clean: null,
        cycle_open_duration_ms: active.openedAtMs === null ? null : Math.max(0, now() - active.openedAtMs),
        direct_reason: active.closeRequestedReason,
        local_close_requested: active.closeRequestedReason !== null,
        last_received_frame_time: active.lastReceivedAt,
        last_fact_time: active.state.latestBookAt ?? active.state.latestTradeAt,
        preceding_error: active.lastError,
        source_health: options.l2Canary?.sourceHealth?.(),
        last_facts: [...active.lastFacts.values()],
        protocol: active.state.exchange === "deribit" ? deribitHeartbeatSummary(active) : undefined
      });
      if (options.operationalSession && !stopping && !finalized && !active.retired) reconnect(active);
      maybeFinalizeFromClose();
    };

    const connect = (state: MutableVenueSmokeState, subscriptions: readonly WsSubscriptionSpec[], attempt: number): ActiveSocket =>
      connectVenueSocket({ state, subscriptions, maxRuntimeMs, socketFactory, restFetcher, now, attempt,
        diagnosticSink: options.diagnosticSink, l2Canary: options.l2Canary, onMessage, onError, onClose });

    const reconnect = (active: ActiveSocket) => {
      if (stopping || finalized || active.retired) return;
      active.state.transportInterruptions += 1;
      if (!recoveryStartedAt.has(active.state)) recoveryStartedAt.set(active.state, now());
      active.retired = true;
      active.state.connected = false;
      if (active.heartbeatTimer) clearInterval(active.heartbeatTimer);
      disconnectL2Canary(active, options.l2Canary);
      liveCycles.delete(active.cycleId);
      const count = (attempts.get(active.state) ?? 0) + 1;
      attempts.set(active.state, count);
      const baseDelay = [1000, 2000, 5000, 15000, 30000, 60000][Math.min(count - 1, 5)]!;
      const delayMs = Math.min(60_000, Math.round(baseDelay * (1 + 0.2 * (options.reconnectRandom ?? Math.random)())));
      const scheduledAt = now();
      emitSocketDiagnostic(active, "WS_RECONNECT_SCHEDULED", now, { attempt: count, backoff_delay_ms: delayMs, last_transport_error: active.lastError });
      if (!active.closed) {
        active.closeRequestedReason = "reconnect";
        emitSocketDiagnostic(active, "WS_LOCAL_CLOSE_REQUEST", now, { reason: "reconnect", action: "terminate" });
        if (active.socket.terminate) active.socket.terminate();
        else active.socket.close(1000, "reconnect");
      }
      const timer = setTimeout(() => {
        reconnectTimers.delete(timer);
        if (stopping || finalized) return;
        emitSocketDiagnostic(active, "WS_RECONNECT_ATTEMPT", now, { attempt: count });
        active.state.builder = new LocalOrderBookBuilder({ freshnessBudgetMs: 10_000 });
        active.state.binanceBootstrapBySymbol = createBinanceBootstrapMap(active.state.exchange, active.state.subscriptions);
        const index = activeSockets.indexOf(active);
        active.state.reconnects += 1;
        activeSockets[index] = connect(active.state, active.subscriptions, active.attempt + 1);
        emitSocketDiagnostic(activeSockets[index]!, "WS_RECONNECT_LINK", now, { previous_connection_id: active.cycleId,
          reconnect_delay_ms: Math.max(0, now()-scheduledAt), scheduled_delay_ms: delayMs });
      }, delayMs);
      reconnectTimers.add(timer);
    };

    const abortHandler = () => requestStop("user_interrupt");
    if (options.signal) {
      options.signal.addEventListener("abort", abortHandler, { once: true });
      if (options.signal.aborted) {
        requestStop("user_interrupt");
      }
    }

    for (const state of stopping ? [] : states) {
      for (const subscriptions of socketSubscriptionGroups(state)) {
        const active = connectVenueSocket({
          state,
          subscriptions,
          maxRuntimeMs,
          socketFactory,
          restFetcher,
          now,
          attempt: options.attempt ?? 1,
          diagnosticSink: options.diagnosticSink,
          l2Canary: options.l2Canary,
          onMessage,
          onError,
          onClose
        });
        activeSockets.push(active);
      }
    }

    plannedStop = () => requestStop(captureDeadline !== undefined && now() >= captureDeadline ? "max_runtime_reached" : "user_interrupt");
    options.deadlineSignal?.addEventListener("abort", plannedStop, { once: true });
    if (options.deadlineSignal?.aborted) plannedStop();
    if (renewable) {
      const checkLease = () => {
        try {
          const remaining=renewable()-Date.now();
          if (remaining<=0) { requestStop("max_runtime_reached"); return; }
          runtimeTimer=setTimeout(checkLease,Math.min(remaining,1000));
        } catch { requestStop("user_interrupt"); }
      };
      checkLease();
    } else runtimeTimer = setTimeout(() => requestStop("max_runtime_reached"), captureDeadline === undefined ? maxRuntimeMs : Math.max(0, captureDeadline - now()));
    if (options.operationalSession) watchdog = setInterval(() => {
      if (stopping || finalized) return;
      const health = options.l2Canary?.sourceHealth?.();
      for (const active of activeSockets) {
        const recoveryStart = recoveryStartedAt.get(active.state);
        if (recoveryStart !== undefined && now() - recoveryStart >= 60_000 && !failedRecovery.has(active.state)) {
          emitSocketDiagnostic(active, "SOURCE_RECOVERY", now, { result: "FAILED", recovery_started_at: recoveryStart, recovery_duration_ms: now() - recoveryStart });
          failedRecovery.add(active.state);
        }
        if (!active.retired && !active.closed) {
          const silenceMs = silenceConfig[active.state.exchange] ?? 60_000;
          const silent = now() - (active.lastReceivedAt ?? active.openedAtMs ?? active.attemptStartedAtMs);
          const pongExpired = active.pingSentAt !== null && now() - active.pingSentAt >= 20_000;
          if (silent >= silenceMs || pongExpired || active.openedAtMs === null && now() - active.attemptStartedAtMs >= 20_000) {
            emitSocketDiagnostic(active, "SOURCE_STALL", now, { phase: pongExpired ? "PONG_TIMEOUT" : active.openedAtMs === null ? "CONNECTING" : "FRAME_SILENCE", silence_ms: silent, threshold_ms: silenceMs });
            reconnect(active);
          } else if (active.openedAtMs !== null && active.socket.ping && now() - (active.lastPingAt ?? active.openedAtMs) >= 15_000) {
            active.lastPingAt = now();
            active.pingSentAt ??= now();
            active.evidence.observe("ping");
            try { active.socket.ping(); } catch (error) { onError(active, error); }
          }
        }
        if (options.tradeOnly) {
          // Recovery still requires current-connection ACK and trades.
          const recovery = recoveryStartedAt.get(active.state);
          if (recovery !== undefined && tradeRecoveryEvidence(active)) {
            emitSocketDiagnostic(active, "SOURCE_RECOVERY", now, { capability: "TRADE_TAPE", result: "RECOVERED", recovery_started_at: recovery, recovery_duration_ms: now() - recovery, evidence: "CURRENT_CONNECTION_ACK_AND_TRADES" });
            recoveryStartedAt.delete(active.state);
            failedRecovery.delete(active.state);
            attempts.set(active.state, 0);
          }
          continue;
        }
        const lanes = health?.filter((lane) => lane.venue === active.state.exchange);
        const healthy = !active.retired && !active.closed && active.openedAtMs !== null && Boolean(lanes?.length)
          && lanes!.every((lane) => lane.live && lane.currentCycleId === active.cycleId
            && lane.currentCycleLastBookFrameAt != null && now() - lane.currentCycleLastBookFrameAt < 20_000);
        if (healthy) {
          const recovery = recoveryStartedAt.get(active.state);
          const stable = now() - active.openedAtMs! >= 10_000 && lanes!.every((lane) => lane.lastLiveAt !== null && now() - lane.lastLiveAt >= 10_000);
          if (recovery !== undefined && stable) {
            emitSocketDiagnostic(active, "SOURCE_RECOVERY", now, { result: "RECOVERED", recovery_started_at: recovery, recovery_duration_ms: now() - recovery });
            recoveryStartedAt.delete(active.state);
            failedRecovery.delete(active.state);
          }
          if (!liveCycles.has(active.cycleId)) {
            liveCycles.add(active.cycleId);
            emitSocketDiagnostic(active, "L2_RESYNC_COMPLETE", now);
          }
          if (stable) attempts.set(active.state, 0);
        } else {
          const phase = active.openedAtMs === null ? "CONNECTING" : "OPEN_NOT_LIVE";
          if (!active.retired && now() - (active.openedAtMs ?? active.attemptStartedAtMs) >= 20_000) {
            emitSocketDiagnostic(active, "SOURCE_STALL", now, { phase, source_health: lanes });
            reconnect(active);
          }
        }
      }
    }, 1000);
  });
}

export function handleBinanceWsMessage(
  state: MutableVenueSmokeState,
  message: unknown,
  receivedAt = new Date().toISOString(),
  normalizedTradeSink?: NormalizedTradeSink,
  now: () => number = Date.now,
  diagnostic?: ActiveSocket
): void {
  state.messagesReceived += 1;

  try {
    const parsed = decodeJsonMessage(message);
    const { data, stream } = unwrapBinanceMessage(parsed);
    const channel = stream ?? stringValue(data.e) ?? "binance";

    if (isBinanceDepthMessage(data, stream)) {
      const event = normalizeBinanceDepthUpdate(parsed, { receivedAt, rawChannel: channel, marketType: state.marketType });
      applyBinanceDepthEvent(state, event, receivedAt);
      return;
    }

    if (isBinanceTradeMessage(data, stream)) {
      const event = normalizeBinanceTrade(parsed, { receivedAt, rawChannel: channel, marketType: state.marketType });
      recordTradeEvents(state, [event], diagnostic, now);
      emitAvailableNormalizedTrades([event], normalizedTradeSink, now);
      return;
    }

    if (isBinanceContextMessage(data, stream)) {
      state.latestTickerAt = receivedAt;
      state.lastHeartbeatAt = receivedAt;
    }
  } catch (error) {
    state.normalizationErrors += 1;
    if (diagnostic) emitSocketDiagnostic(diagnostic, "NORMALIZATION_REJECTED", now, { ...normalizationRejection(message, error, receivedAt), normalization_count: state.normalizationErrors });
  }
}

export function handleHyperliquidWsMessage(
  state: MutableVenueSmokeState,
  message: unknown,
  receivedAt = new Date().toISOString(),
  normalizedTradeSink?: NormalizedTradeSink,
  now: () => number = Date.now,
  diagnostic?: ActiveSocket
): void {
  state.messagesReceived += 1;

  try {
    const parsed = decodeJsonMessage(message);
    const record = asRecord(parsed);
    const channel = stringValue(record.channel);

    if (channel === "subscriptionResponse") {
      state.subscribeAcks += 1;
      state.lastHeartbeatAt = receivedAt;
      emitSubscriptionDiagnostic(diagnostic, "WS_SUBSCRIBE_ACK", receivedAt, parsed, true);
      return;
    }

    if (channel === "pong") {
      state.lastHeartbeatAt = receivedAt;
      return;
    }

    if (channel === "l2Book") {
      const event = normalizeHyperliquidL2Book(parsed, { receivedAt, rawChannel: channel });
      applyBookEvent(state, event, receivedAt);
      return;
    }

    if (channel === "trades") {
      const events = normalizeHyperliquidTrades(parsed, { receivedAt, rawChannel: channel });
      recordTradeEvents(state, events, diagnostic, now);
      emitAvailableNormalizedTrades(events, normalizedTradeSink, now);
      return;
    }

    if (channel === "activeAssetCtx") {
      state.latestTickerAt = receivedAt;
      state.lastHeartbeatAt = receivedAt;
    }
  } catch (error) {
    state.normalizationErrors += 1;
    if (diagnostic) emitSocketDiagnostic(diagnostic, "NORMALIZATION_REJECTED", now, { ...normalizationRejection(message, error, receivedAt), normalization_count: state.normalizationErrors });
  }
}

export function handleOkxWsMessage(
  state: MutableVenueSmokeState,
  message: unknown,
  receivedAt = new Date().toISOString(),
  normalizedTradeSink?: NormalizedTradeSink,
  now: () => number = Date.now,
  diagnostic?: ActiveSocket
): void {
  state.messagesReceived += 1;

  try {
    const parsed = decodeJsonMessage(message);
    if (parsed === "pong") {
      state.lastHeartbeatAt = receivedAt;
      return;
    }

    const record = asRecord(parsed);
    const event = stringValue(record.event);
    const arg = optionalRecord(record.arg);
    const channel = stringValue(arg?.channel);

    if (event === "subscribe") {
      state.subscribeAcks += 1;
      state.lastHeartbeatAt = receivedAt;
      emitSubscriptionDiagnostic(diagnostic, "WS_SUBSCRIBE_ACK", receivedAt, parsed, true);
      return;
    }

    if (event === "error") {
      state.connectionErrors.push(compactVenueError("OKX", record));
      emitSubscriptionDiagnostic(diagnostic, "WS_SUBSCRIBE_ERROR", receivedAt, parsed, false);
      return;
    }

    if (channel !== null && isOkxBookChannel(channel)) {
      const book = normalizeOkxBook(parsed, { receivedAt, rawChannel: channel, marketType: state.marketType });
      applyBookEvent(state, book, receivedAt);
      return;
    }

    if (channel === "trades") {
      const trades = normalizeOkxTrades(parsed, { receivedAt, rawChannel: channel, marketType: state.marketType });
      recordTradeEvents(state, trades, diagnostic, now);
      emitAvailableNormalizedTrades(trades, normalizedTradeSink, now);
      return;
    }

    if (channel === "tickers" || channel === "funding-rate" || channel === "open-interest" || channel === "mark-price" || channel === "index-tickers") {
      state.latestTickerAt = receivedAt;
      state.lastHeartbeatAt = receivedAt;
    }
  } catch (error) {
    state.normalizationErrors += 1;
    if (diagnostic) emitSocketDiagnostic(diagnostic, "NORMALIZATION_REJECTED", now, { ...normalizationRejection(message, error, receivedAt), normalization_count: state.normalizationErrors });
  }
}

export function handleBybitWsMessage(
  state: MutableVenueSmokeState,
  message: unknown,
  receivedAt = new Date().toISOString(),
  normalizedTradeSink?: NormalizedTradeSink,
  now: () => number = Date.now,
  diagnostic?: ActiveSocket
): void {
  state.messagesReceived += 1;

  try {
    const parsed = decodeJsonMessage(message);
    if (parsed === "pong") {
      state.lastHeartbeatAt = receivedAt;
      return;
    }

    const record = asRecord(parsed);
    const op = stringValue(record.op);
    const topic = stringValue(record.topic);

    if (op === "subscribe") {
      if (record.success === false) {
        state.connectionErrors.push(compactVenueError("Bybit", record));
        emitSubscriptionDiagnostic(diagnostic, "WS_SUBSCRIBE_ERROR", receivedAt, parsed, false);
      } else {
        state.subscribeAcks += 1;
        state.lastHeartbeatAt = receivedAt;
        emitSubscriptionDiagnostic(diagnostic, "WS_SUBSCRIBE_ACK", receivedAt, parsed, true);
      }
      return;
    }

    if (op === "pong" || stringValue(record.ret_msg) === "pong") {
      state.lastHeartbeatAt = receivedAt;
      return;
    }

    if (topic !== null && isBybitOrderBookTopic(topic)) {
      const book = normalizeBybitOrderBook(parsed, { receivedAt, rawChannel: topic, marketType: state.marketType });
      applyBookEvent(state, book, receivedAt);
      return;
    }

    if (topic !== null && isBybitTradeTopic(topic)) {
      const trades = normalizeBybitTrades(parsed, { receivedAt, rawChannel: topic, marketType: state.marketType });
      recordTradeEvents(state, trades, diagnostic, now);
      emitAvailableNormalizedTrades(trades, normalizedTradeSink, now);
      return;
    }

    if (topic !== null && topic.startsWith("tickers.")) {
      state.latestTickerAt = receivedAt;
      state.lastHeartbeatAt = receivedAt;
    }
  } catch (error) {
    state.normalizationErrors += 1;
    if (diagnostic) emitSocketDiagnostic(diagnostic, "NORMALIZATION_REJECTED", now, { ...normalizationRejection(message, error, receivedAt), normalization_count: state.normalizationErrors });
  }
}


export function handleBitgetWsMessage(
  state: MutableVenueSmokeState,
  message: unknown,
  receivedAt = new Date().toISOString(),
  normalizedTradeSink?: NormalizedTradeSink,
  now: () => number = Date.now,
  diagnostic?: ActiveSocket
): void {
  state.messagesReceived += 1;

  try {
    const parsed = decodeJsonMessage(message);
    if (parsed === "pong") {
      state.lastHeartbeatAt = receivedAt;
      return;
    }

    const record = asRecord(parsed);
    const event = stringValue(record.event);
    const arg = optionalRecord(record.arg);
    const channel = stringValue(arg?.channel);

    if (event === "subscribe") {
      const code = stringValue(record.code);
      if (code !== null && code !== "0") {
        state.connectionErrors.push(compactVenueError("Bitget", record));
        emitSubscriptionDiagnostic(diagnostic, "WS_SUBSCRIBE_ERROR", receivedAt, parsed, false);
      } else {
        state.subscribeAcks += 1;
        state.lastHeartbeatAt = receivedAt;
        emitSubscriptionDiagnostic(diagnostic, "WS_SUBSCRIBE_ACK", receivedAt, parsed, true);
      }
      return;
    }

    if (event === "error") {
      state.connectionErrors.push(compactVenueError("Bitget", record));
      emitSubscriptionDiagnostic(diagnostic, "WS_SUBSCRIBE_ERROR", receivedAt, parsed, false);
      return;
    }

    if (channel !== null && isBitgetBookChannel(channel)) {
      const book = normalizeBitgetBook(parsed, { receivedAt, rawChannel: channel, marketType: state.marketType });
      applyBookEvent(state, book, receivedAt);
      return;
    }

    if (channel === "trade") {
      const trades = normalizeBitgetTrades(parsed, { receivedAt, rawChannel: channel, marketType: state.marketType });
      recordTradeEvents(state, trades, diagnostic, now);
      emitAvailableNormalizedTrades(trades, normalizedTradeSink, now);
      return;
    }

    if (channel === "ticker") {
      state.latestTickerAt = receivedAt;
      state.lastHeartbeatAt = receivedAt;
    }
  } catch (error) {
    state.normalizationErrors += 1;
    if (diagnostic) emitSocketDiagnostic(diagnostic, "NORMALIZATION_REJECTED", now, { ...normalizationRejection(message, error, receivedAt), normalization_count: state.normalizationErrors });
  }
}

export function handleDeribitWsMessage(
  state: MutableVenueSmokeState,
  message: unknown,
  receivedAt = new Date().toISOString(),
  normalizedTradeSink?: NormalizedTradeSink,
  now: () => number = Date.now,
  diagnostic?: ActiveSocket
): void {
  state.messagesReceived += 1;

  try {
    const parsed = decodeJsonMessage(message);
    const record = asRecord(parsed);
    const error = optionalRecord(record.error);

    if (record.id === DERIBIT_SET_HEARTBEAT_REQUEST_ID) {
      if (error || record.result !== "ok") {
        state.connectionErrors.push(compactVenueError("Deribit heartbeat", { code: error?.code, msg: error?.message ?? "unexpected set_heartbeat response" }));
        if (diagnostic) emitSocketDiagnostic(diagnostic, "DERIBIT_HEARTBEAT_CONFIG_ERROR", now, {
          request_id: record.id,
          error_code: error?.code ?? null,
          error_message: stringValue(error?.message) ?? "unexpected set_heartbeat response"
        }, receivedAt);
      } else if (diagnostic) {
        emitSocketDiagnostic(diagnostic, "DERIBIT_HEARTBEAT_CONFIGURED", now, {
          request_id: record.id,
          result: record.result,
          interval_seconds: DERIBIT_HEARTBEAT_INTERVAL_SECONDS
        }, receivedAt);
      }
      return;
    }

    if (typeof record.id === "string" && record.id.startsWith(DERIBIT_TEST_REQUEST_ID_PREFIX)) {
      if (error && diagnostic) emitSocketDiagnostic(diagnostic, "DERIBIT_TEST_RESPONSE_ERROR", now, {
        request_id: record.id,
        error_code: error.code ?? null,
        error_message: stringValue(error.message)
      }, receivedAt);
      return;
    }

    const params = optionalRecord(record.params);
    if (record.method === "heartbeat" && diagnostic) {
      const type = stringValue(params?.type);
      diagnostic.deribitHeartbeatCount += 1;
      diagnostic.lastDeribitHeartbeatAt = receivedAt;
      if (type === "test_request") {
        diagnostic.deribitTestRequestCount += 1;
        diagnostic.lastDeribitTestRequestAt = receivedAt;
        emitSocketDiagnostic(diagnostic, "DERIBIT_TEST_REQUEST", now, {
          heartbeat_count: diagnostic.deribitHeartbeatCount,
          test_request_count: diagnostic.deribitTestRequestCount
        }, receivedAt);
        sendDeribitTestResponse(diagnostic, now, receivedAt);
      }
      return;
    }

    if (error) {
      if (deribitSubscriptionForMessage(state, record) !== undefined) state.subscriptionErrors += 1;
      state.connectionErrors.push(compactVenueError("Deribit", { code: error.code, msg: error.message }));
      emitSubscriptionDiagnostic(diagnostic, "WS_SUBSCRIBE_ERROR", receivedAt, parsed, false);
      return;
    }

    if (record.id !== undefined && Array.isArray(record.result)) {
      const subscription = deribitSubscriptionForMessage(state, record);
      const acknowledged = record.result.filter((value): value is string => typeof value === "string");
      if (subscription !== undefined && acknowledged.includes(subscription.subscriptionKey)) {
        state.subscribeAcks += 1;
        if (!state.subscriptionChannelsAcknowledged.includes(subscription.subscriptionKey)) state.subscriptionChannelsAcknowledged.push(subscription.subscriptionKey);
        state.lastHeartbeatAt = receivedAt;
        emitSubscriptionDiagnostic(diagnostic, "WS_SUBSCRIBE_ACK", receivedAt, parsed, true, subscription);
      } else {
        state.subscriptionErrors += 1;
        emitSubscriptionDiagnostic(diagnostic, "WS_SUBSCRIBE_ERROR", receivedAt, parsed, false, subscription);
      }
      return;
    }

    const channel = stringValue(params?.channel ?? record.channel);

    if (channel !== null && isDeribitBookChannel(channel)) {
      const book = normalizeDeribitBook(parsed, { receivedAt, rawChannel: channel, marketType: state.marketType });
      applyBookEvent(state, book, receivedAt);
      return;
    }

    if (channel !== null && isDeribitTradeChannel(channel)) {
      const trades = normalizeDeribitTrades(parsed, { receivedAt, rawChannel: channel, marketType: state.marketType });
      recordTradeEvents(state, trades, diagnostic, now);
      emitAvailableNormalizedTrades(trades, normalizedTradeSink, now);
      return;
    }

    if (channel !== null && channel.startsWith("ticker.")) {
      state.latestTickerAt = receivedAt;
      state.lastHeartbeatAt = receivedAt;
    }
  } catch (error) {
    state.normalizationErrors += 1;
    if (diagnostic) emitSocketDiagnostic(diagnostic, "NORMALIZATION_REJECTED", now, { ...normalizationRejection(message, error, receivedAt), normalization_count: state.normalizationErrors });
  }
}
function createVenueState(exchange: WsLiveSmokeVenue, requestedSymbols: readonly string[], marketType: "spot" | "perp", tradeOnly = false, booksOnly = false): MutableVenueSmokeState {
  const capability = getWsVenueCapability(exchange as ExchangeName, marketType);
  if (!capability) {
    throw new Error(`Unsupported live smoke venue: ${exchange}`);
  }
  const plannedSubscriptions = buildWsSubscriptions(capability, requestedSymbols, { includeContext: !tradeOnly });
  const subscriptions = plannedSubscriptions.filter((subscription) =>
    tradeOnly ? subscription.channelType === "trades" : booksOnly ? subscription.channelType === "book" : true
  );
  const symbols = [...new Set(subscriptions.map((subscription) => subscription.symbol))];

  return {
    exchange,
    marketType,
    symbols,
    subscriptions,
    builder: new LocalOrderBookBuilder({ freshnessBudgetMs: 10_000 }),
    connected: false,
    closed: false,
    connectionErrors: [],
    subscribeAcks: 0,
    subscriptionChannelsSent: [],
    subscriptionChannelsAcknowledged: [],
    subscriptionErrors: 0,
    transportInterruptions: 0,
    messagesReceived: 0,
    bookMessagesNormalized: 0,
    tradeMessagesNormalized: 0,
    normalizationErrors: 0,
    sequenceGaps: 0,
    crossedBooks: 0,
    staleBooks: 0,
    reconnects: 0,
    restBootstrapRequests: 0,
    restBootstrapSucceeded: 0,
    restBootstrapFailed: 0,
    bootstrapBufferedDeltas: 0,
    bootstrapDroppedDeltas: 0,
    bootstrapAlignedDeltas: 0,
    bootstrapAlignmentFailures: 0,
    binanceBootstrapBySymbol: createBinanceBootstrapMap(exchange, subscriptions),
    latestBookAt: null,
    latestTradeAt: null,
    latestTickerAt: null,
    lastHeartbeatAt: null,
    notes: venueNotes(exchange)
  };
}

function createBinanceBootstrapMap(exchange: WsLiveSmokeVenue, subscriptions: readonly WsSubscriptionSpec[]) {
  if (exchange !== "binance") return null;

  return new Map(
    subscriptions
      .filter((subscription) => subscription.enabled && subscription.channelType === "book" && subscription.restBootstrapEndpoint !== null)
      .map((subscription) => [
        subscription.symbol,
        createBinanceBootstrapBookState({
          symbol: subscription.symbol,
          venueSymbol: subscription.venueSymbol,
          restEndpoint: subscription.restBootstrapEndpoint ?? ""
        })
      ])
  );
}
function connectVenueSocket(input: {
  state: MutableVenueSmokeState;
  subscriptions: readonly WsSubscriptionSpec[];
  maxRuntimeMs: number;
  socketFactory: WebSocketFactory;
  restFetcher: RestJsonFetcher;
  now: () => number;
  attempt: number;
  diagnosticSink?: WsSessionDiagnosticSink;
  l2Canary?: L2LiveCanaryTransport;
  onMessage: (active: ActiveSocket, message: unknown) => void;
  onError: (active: ActiveSocket, error: unknown) => void;
  onClose: (active: ActiveSocket, code: unknown, reason: unknown) => void;
}): ActiveSocket {
  const url = buildVenueSocketUrl(input.state, input.subscriptions);
  const cycleId = randomUUID();
  const worker = `${input.state.exchange}-${input.state.marketType}`;
  emitDiagnostic(input.diagnosticSink, input.state, worker, cycleId, "WS_CONNECT_ATTEMPT", input.now, {
    attempt: input.attempt,
    endpoint: url,
    ack_supported: input.state.exchange !== "binance"
  });
  let factoryError: unknown;
  let socket: LiveWebSocketLike;
  try { socket = input.socketFactory(url, input.state.exchange); }
  catch (error) {
    factoryError = error;
    socket = { on: () => undefined, send: () => undefined, close: () => undefined };
  }
  const active: ActiveSocket = {
    evidence: new ConnectionEvidence(cycleId, input.now),
    acknowledgedChannels: new Set(),
    attemptStartedAtMs: input.now(),
    retired: false, attempt: input.attempt, lastReceivedAt: null, lastError: null, pingSentAt: null, lastPingAt: null,
    socket,
    state: input.state,
    subscriptions: input.subscriptions,
    cycleId,
    worker,
    openedAtMs: null,
    closeRequestedReason: null,
    firstFactLanes: new Set(),
    lastFacts: new Map(),
    diagnosticSink: input.diagnosticSink,
    closed: false,
    heartbeatTimer: null,
    deribitHeartbeatCount: 0,
    deribitTestRequestCount: 0,
    deribitTestResponsesSent: 0,
    lastDeribitHeartbeatAt: null,
    lastDeribitTestRequestAt: null,
    lastDeribitTestResponseAt: null,
    l2Disconnected: false
  };

  if (input.l2Canary && isL2CanaryVenue(input.state.exchange)) {
    const restEndpoint = input.subscriptions.find((subscription) => subscription.channelType === "book")?.restBootstrapEndpoint ?? null;
    input.l2Canary.onAttempt?.({ venue: input.state.exchange, cycleId, restEndpoint });
  }

  socket.on("open", () => {
    if (active.retired || active.closed || active.closeRequestedReason !== null) return;
    active.openedAtMs = input.now();
    const openedAt = new Date(active.openedAtMs).toISOString();
    input.state.connected = true;
    input.state.lastHeartbeatAt = openedAt;
    emitSocketDiagnostic(active, "WS_OPEN", input.now);
    if (input.attempt > 1) emitSocketDiagnostic(active, "WS_RECONNECTED", input.now);
    if (input.l2Canary) emitSocketDiagnostic(active, "L2_RESYNC_START", input.now);

    if (input.l2Canary && isL2CanaryVenue(input.state.exchange)) {
      const restEndpoint = input.subscriptions.find((subscription) => subscription.channelType === "book")?.restBootstrapEndpoint ?? null;
      input.l2Canary.onConnect({ venue: input.state.exchange, cycleId, restEndpoint });
    }

    if (!input.l2Canary && input.state.exchange === "binance" && input.subscriptions.some((subscription) => subscription.channelType === "book")) {
      void startBinanceRestBootstraps(input.state, input.restFetcher, input.now, active);
    }

    if (input.state.exchange !== "binance") {
      sendSocketSubscriptions(active, input.now);
    } else {
      emitSocketDiagnostic(active, "WS_SUBSCRIBE_SENT", input.now, { channels: input.subscriptions.map((subscription) => subscription.subscriptionKey), via: "combined_stream_url" });
    }

    if (input.state.exchange === "deribit") {
      sendDeribitHeartbeatSetup(active, input.now);
    }

    if (input.state.exchange === "hyperliquid") {
      active.heartbeatTimer = startHyperliquidHeartbeat(socket, input.maxRuntimeMs);
    }
    if (input.state.exchange === "bitget") {
      active.heartbeatTimer = startVenueHeartbeat(input.state, socket, input.maxRuntimeMs);
    }
  });
  for (const frame of ["ping", "pong"]) socket.on(frame, () => {
    if (active.retired || active.closed) return;
    active.lastReceivedAt = input.now();
    active.pingSentAt = null;
    active.evidence.observe("frame");
    if (frame === "pong") active.evidence.observe("pong");
    emitSocketDiagnostic(active, "WS_HEARTBEAT", input.now, { frame });
  });
  socket.on("connection_timing", (timing) => emitSocketDiagnostic(active, "WS_CONNECTION_TIMING", input.now, timing as Record<string, unknown>));
  socket.on("message", (message) => input.onMessage(active, message));
  socket.on("error", (error) => input.onError(active, error));
  socket.on("close", (code, reason) => input.onClose(active, code, reason));
  if (factoryError !== undefined) queueMicrotask(() => input.onError(active, factoryError));

  return active;
}

export function createDefaultWebSocket(url: string, maxPayload?: number): WebSocket {
  const started = performance.now();
  const literal = isIP(new URL(url).hostname.replace(/^\[|\]$/g, "")) !== 0;
  let stage = literal ? "TCP_CONNECT" : "DNS";
  let stageStarted = started;
  const timings: Record<string, unknown> = { dns_ms: literal ? 0 : null, tcp_connect_ms: null, tls_handshake_ms: null };
  const socket = new WebSocket(url, { ...(maxPayload === undefined ? {} : { maxPayload }), handshakeTimeout: 10_000, finishRequest(request) {
    request.on("socket", transport => {
      if (transport.remoteAddress) stage = "HTTP_UPGRADE";
      transport.once("lookup", error => {
        timings.dns_ms = performance.now() - stageStarted;
        if (!error) { stage = "TCP_CONNECT"; stageStarted = performance.now(); }
      });
      transport.once("connect", () => {
        // IP literals have no DNS lookup event.
        if (stage === "DNS") timings.dns_ms = 0;
        timings.tcp_connect_ms = performance.now() - stageStarted;
        stage = url.startsWith("wss:") ? "TLS_HANDSHAKE" : "HTTP_UPGRADE";
        stageStarted = performance.now();
      });
      transport.once("secureConnect", () => {
        timings.tls_handshake_ms = performance.now() - stageStarted;
        stage = "HTTP_UPGRADE"; stageStarted = performance.now();
      });
    });
    request.end();
  } });
  const report = (error?: Error) => {
    const elapsed = performance.now() - stageStarted;
    const key = ({ DNS: "dns_ms", TCP_CONNECT: "tcp_connect_ms", TLS_HANDSHAKE: "tls_handshake_ms" } as Record<string, string>)[stage];
    if (error && key) timings[key] = elapsed;
    socket.emit("connection_timing", { ...timings, error_stage: error ? stage : null,
      stage_elapsed_ms: elapsed, total_ms: performance.now() - started, error: error?.message ?? null });
  };
  socket.once("open", () => report());
  socket.once("error", report);
  return socket;
}

async function fetchJson(url: string): Promise<unknown> {
  const response = await fetch(url, { headers: { accept: "application/json" } });
  if (!response.ok) {
    throw new Error(`Binance REST bootstrap failed with HTTP ${response.status}`);
  }
  return response.json();
}

function buildVenueSocketUrl(state: MutableVenueSmokeState, subscriptions: readonly WsSubscriptionSpec[] = state.subscriptions) {
  if (state.exchange === "binance") {
    return buildBinanceCombinedStreamUrl(subscriptions);
  }

  const capability = getWsVenueCapability(state.exchange, state.marketType);
  if (!capability) {
    throw new Error(`Unsupported live smoke venue: ${state.exchange}`);
  }
  return capability.publicWebSocketEndpoint;
}

function buildBinanceCombinedStreamUrl(subscriptions: readonly WsSubscriptionSpec[]) {
  const endpoints = [...new Set(subscriptions.filter((subscription) => subscription.enabled).map((subscription) => subscription.endpoint))];
  if (endpoints.length !== 1 || endpoints[0] === undefined) {
    throw new Error("Binance combined stream groups must contain one routed endpoint");
  }
  const streamKeys = subscriptions.filter((subscription) => subscription.enabled).map((subscription) => subscription.subscriptionKey);
  const combinedBase = endpoints[0].replace(/\/ws$/, "/stream");
  return `${combinedBase}?streams=${streamKeys.join("/")}`;
}

function socketSubscriptionGroups(state: MutableVenueSmokeState): readonly (readonly WsSubscriptionSpec[])[] {
  if (state.exchange !== "binance") return [state.subscriptions];
  const byEndpoint = new Map<string, WsSubscriptionSpec[]>();
  for (const subscription of state.subscriptions.filter((item) => item.enabled)) {
    byEndpoint.set(subscription.endpoint, [...(byEndpoint.get(subscription.endpoint) ?? []), subscription]);
  }
  return [...byEndpoint.values()];
}

async function startBinanceRestBootstraps(state: MutableVenueSmokeState, restFetcher: RestJsonFetcher, now: () => number, active?: ActiveSocket) {
  if (!state.binanceBootstrapBySymbol) return;

  await Promise.all(
    [...state.binanceBootstrapBySymbol.values()].map(async (bootstrap) => {
      state.restBootstrapRequests += 1;
      try {
        const payload = await restFetcher(bootstrap.restEndpoint);
        if (active?.retired) return;
        const receivedAt = new Date(now()).toISOString();
        const snapshot = normalizeBinanceRestDepthSnapshot(payload, {
          symbol: bootstrap.symbol,
          receivedAt,
          rawChannel: "fapi/v1/depth"
        });
        const result = applyBinanceRestSnapshotAndBufferedDeltas(bootstrap, snapshot, (event) => applyBookEventToBuilder(state, event, event.receivedAt));
        state.restBootstrapSucceeded += 1;
        recordBinanceAlignmentResult(state, result);
      } catch {
        if (active?.retired) return;
        state.restBootstrapFailed += 1;
      }
    })
  );
}

function recordBinanceAlignmentResult(state: MutableVenueSmokeState, result: BinanceBufferedAlignmentResult) {
  state.bootstrapAlignedDeltas += result.appliedDeltas;
  state.bootstrapDroppedDeltas += result.droppedDeltas;
  if (result.alignmentFailed) {
    state.bootstrapAlignmentFailures += 1;
  }
}
function sendSocketSubscriptions(active: ActiveSocket, now: () => number) {
  for (const subscription of active.subscriptions) {
    if (!subscription.enabled || subscription.payload === null) continue;
    try {
      active.socket.send(JSON.stringify(subscription.payload));
      if (!active.state.subscriptionChannelsSent.includes(subscription.subscriptionKey)) active.state.subscriptionChannelsSent.push(subscription.subscriptionKey);
      emitSocketDiagnostic(active, "WS_SUBSCRIBE_SENT", now, subscriptionDetails(subscription));
    } catch (error) {
      active.state.connectionErrors.push(safeErrorMessage(error));
      emitSocketDiagnostic(active, "WS_SUBSCRIBE_ERROR", now, {
        ...subscriptionDetails(subscription),
        success: false,
        error_type: error instanceof Error ? error.name : typeof error,
        error_code: errorCode(error),
        error_message: safeErrorMessage(error)
      });
    }
  }
}

function sendDeribitHeartbeatSetup(active: ActiveSocket, now: () => number): void {
  try {
    active.socket.send(JSON.stringify({
      jsonrpc: "2.0",
      id: DERIBIT_SET_HEARTBEAT_REQUEST_ID,
      method: "public/set_heartbeat",
      params: { interval: DERIBIT_HEARTBEAT_INTERVAL_SECONDS }
    }));
    emitSocketDiagnostic(active, "DERIBIT_HEARTBEAT_CONFIG_SENT", now, {
      request_id: DERIBIT_SET_HEARTBEAT_REQUEST_ID,
      interval_seconds: DERIBIT_HEARTBEAT_INTERVAL_SECONDS
    });
  } catch (error) {
    active.state.connectionErrors.push(safeErrorMessage(error));
    emitSocketDiagnostic(active, "DERIBIT_HEARTBEAT_CONFIG_ERROR", now, {
      request_id: DERIBIT_SET_HEARTBEAT_REQUEST_ID,
      error_code: errorCode(error),
      error_message: safeErrorMessage(error)
    });
  }
}

function sendDeribitTestResponse(active: ActiveSocket, now: () => number, receivedAt: string): void {
  if (active.closed || active.closeRequestedReason !== null) return;
  const requestId = `${DERIBIT_TEST_REQUEST_ID_PREFIX}${active.deribitTestRequestCount}`;
  try {
    active.socket.send(JSON.stringify({ jsonrpc: "2.0", id: requestId, method: "public/test", params: {} }));
    active.deribitTestResponsesSent += 1;
    active.lastDeribitTestResponseAt = receivedAt;
    emitSocketDiagnostic(active, "DERIBIT_TEST_RESPONSE_SENT", now, {
      request_id: requestId,
      test_responses_sent: active.deribitTestResponsesSent
    }, receivedAt);
  } catch (error) {
    active.state.connectionErrors.push(safeErrorMessage(error));
    emitSocketDiagnostic(active, "DERIBIT_TEST_RESPONSE_ERROR", now, {
      request_id: requestId,
      error_code: errorCode(error),
      error_message: safeErrorMessage(error)
    }, receivedAt);
  }
}

function deribitHeartbeatSummary(active: ActiveSocket): Record<string, unknown> {
  return {
    heartbeat_count: active.deribitHeartbeatCount,
    test_request_count: active.deribitTestRequestCount,
    test_responses_sent: active.deribitTestResponsesSent,
    last_server_heartbeat_at: active.lastDeribitHeartbeatAt,
    last_test_request_at: active.lastDeribitTestRequestAt,
    last_test_response_at: active.lastDeribitTestResponseAt
  };
}

function startHyperliquidHeartbeat(socket: LiveWebSocketLike, maxRuntimeMs: number): NodeJS.Timeout | null {
  const intervalMs = HYPERLIQUID_PERP_WS_CAPABILITY.heartbeat.intervalMs;
  const pingPayload = HYPERLIQUID_PERP_WS_CAPABILITY.heartbeat.pingPayload;
  if (!intervalMs || !pingPayload || maxRuntimeMs < intervalMs) return null;

  const timer = setInterval(() => {
    try {
      socket.send(typeof pingPayload === "string" ? pingPayload : JSON.stringify(pingPayload));
    } catch {
      // The bounded smoke records connection errors through the socket error path.
    }
  }, intervalMs);
  timer.unref?.();
  return timer;
}


function startVenueHeartbeat(state: MutableVenueSmokeState, socket: LiveWebSocketLike, maxRuntimeMs: number): NodeJS.Timeout | null {
  const capability = getWsVenueCapability(state.exchange, state.marketType);
  const intervalMs = capability?.heartbeat.intervalMs;
  const pingPayload = capability?.heartbeat.pingPayload;
  if (!intervalMs || !pingPayload || maxRuntimeMs < intervalMs) return null;

  const timer = setInterval(() => {
    try {
      socket.send(typeof pingPayload === "string" ? pingPayload : JSON.stringify(pingPayload));
    } catch {
      // The bounded smoke records connection errors through the socket error path.
    }
  }, intervalMs);
  timer.unref?.();
  return timer;
}
function closeActiveSocket(active: ActiveSocket, reason: WsLiveSmokeStopReason) {
  if (active.closed) return;
  active.closeRequestedReason = reason;
  emitSocketDiagnostic(active, "WS_LOCAL_CLOSE_REQUEST", active.evidence.now, { reason, action: "close" });
  try {
    active.socket.close(1000, reason);
  } catch {
    active.socket.terminate?.();
  }
}

function applyBookEvent(state: MutableVenueSmokeState, event: NormalizedBookEvent, receivedAt: string) {
  state.bookMessagesNormalized += 1;
  return applyBookEventToBuilder(state, event, receivedAt);
}

function applyBookEventToBuilder(state: MutableVenueSmokeState, event: NormalizedBookEvent, receivedAt: string) {
  const quality = state.builder.apply(event, { nowMs: Date.parse(receivedAt) });
  state.latestBookAt = event.timestamp;
  state.lastHeartbeatAt = receivedAt;
  if (quality.sequenceGap) state.sequenceGaps += 1;
  if (quality.crossedBook) state.crossedBooks += 1;
  if (quality.status === "stale" || quality.reasonCodes.includes("stale_book")) state.staleBooks += 1;
  return quality;
}

function applyBinanceDepthEvent(state: MutableVenueSmokeState, event: NormalizedBookEvent, receivedAt: string) {
  const bootstrap = state.binanceBootstrapBySymbol?.get(event.symbol);
  if (!bootstrap) {
    applyBookEvent(state, event, receivedAt);
    return;
  }

  state.bookMessagesNormalized += 1;
  state.latestBookAt = event.timestamp;
  state.lastHeartbeatAt = receivedAt;

  if (!bootstrap.snapshotApplied || !bootstrap.aligned) {
    state.bootstrapBufferedDeltas += 1;
  }

  const result = applyOrBufferBinanceDepthDelta(bootstrap, event, (alignedEvent) => applyBookEventToBuilder(state, alignedEvent, alignedEvent.receivedAt));
  recordBinanceAlignmentResult(state, result);
}

function recordTradeEvents(state: MutableVenueSmokeState, events: readonly NormalizedTradeEvent[], diagnostic?: ActiveSocket, now: () => number = Date.now) {
  state.tradeMessagesNormalized += events.length;
  state.latestTradeAt = latestTimestamp(events.map((event) => event.timestamp)) ?? state.latestTradeAt;
  state.lastHeartbeatAt = latestTimestamp(events.map((event) => event.receivedAt)) ?? state.lastHeartbeatAt;
  if (!diagnostic) return;
  for (const event of events) {
    diagnostic.evidence.observe("market");
    const lane = `${event.symbol}|TRADES`;
    const fact = {
      lane,
      symbol: event.symbol,
      received_time: event.receivedAt,
      exchange_event_time: event.timestamp,
      sequence: event.sequence,
      trade_id: event.tradeId
    };
    if (diagnostic.lastFacts.has(lane) || diagnostic.lastFacts.size < 64) diagnostic.lastFacts.set(lane, fact);
    if (diagnostic.firstFactLanes.has(lane)) continue;
    diagnostic.firstFactLanes.add(lane);
    emitSocketDiagnostic(diagnostic, "WS_FIRST_FACT", now, {
      ...fact,
      protocol: state.exchange === "deribit" ? { trade_seq: event.sequence } : undefined
    }, event.receivedAt);
  }
}

function disconnectL2Canary(active: ActiveSocket, canary: L2LiveCanaryTransport | undefined): void {
  if (!canary || active.l2Disconnected || !isL2CanaryVenue(active.state.exchange)) return;
  active.l2Disconnected = true;
  canary.onDisconnect({ venue: active.state.exchange, cycleId: active.cycleId });
}

function isL2CanaryVenue(venue: WsLiveSmokeVenue): venue is L2Venue {
  return venue === "binance" || venue === "okx" || venue === "bybit";
}

function emitSubscriptionDiagnostic(
  active: ActiveSocket | undefined,
  eventType: "WS_SUBSCRIBE_ACK" | "WS_SUBSCRIBE_ERROR",
  timestampUtc: string,
  message: unknown,
  success: boolean,
  knownSubscription?: WsSubscriptionSpec
): void {
  if (!active) return;
  const record = optionalRecord(message);
  const subscription = knownSubscription ?? subscriptionForResponse(active, record);
  if (success && subscription) active.acknowledgedChannels.add(subscription.subscriptionKey);
  const error = optionalRecord(record?.error);
  emitSocketDiagnostic(active, eventType, Date.now, {
    ...subscriptionDetails(subscription),
    success,
    error_code: error?.code ?? record?.code ?? record?.ret_code ?? null,
    error_message: stringValue(error?.message ?? record?.msg ?? record?.message ?? record?.ret_msg),
    protocol: responseProtocolDetails(active.state.exchange, record)
  }, timestampUtc);
}

function subscriptionForResponse(active: ActiveSocket, message: RecordLike | null): WsSubscriptionSpec | undefined {
  if (!message) return undefined;
  if (active.state.exchange === "deribit") return deribitSubscriptionForMessage(active.state, message);
  const arg = optionalRecord(message.arg);
  const data = optionalRecord(message.data);
  const subscription = optionalRecord(data?.subscription);
  const channel = stringValue(arg?.channel ?? subscription?.type);
  const instrument = stringValue(arg?.instId ?? subscription?.coin);
  return active.subscriptions.find((candidate) =>
    (channel === null || candidate.channelName === channel)
    && (instrument === null || candidate.venueSymbol === instrument || candidate.symbol === instrument)
  );
}

function subscriptionDetails(subscription: WsSubscriptionSpec | undefined): Record<string, unknown> {
  if (!subscription) return { symbol: null, channel: null, request_id: null };
  const payload = optionalRecord(subscription.payload);
  return {
    symbol: subscription.symbol,
    channel: subscription.subscriptionKey,
    request_id: payload?.id ?? payload?.req_id ?? null
  };
}

function responseProtocolDetails(venue: WsLiveSmokeVenue, message: RecordLike | null): Record<string, unknown> | undefined {
  if (!message) return undefined;
  if (venue === "deribit") return { jsonrpc_request_id: message.id ?? null, deribit_error_code: optionalRecord(message.error)?.code ?? null };
  if (venue === "binance") return { subscription_id: message.id ?? null };
  return undefined;
}

function tradeRecoveryEvidence(active: ActiveSocket): boolean {
  const trades = active.subscriptions.filter(subscription => subscription.channelType === "trades");
  return !active.retired && !active.closed && active.openedAtMs !== null && trades.length > 0 && trades.every(subscription =>
    (active.state.exchange === "binance" || active.acknowledgedChannels.has(subscription.subscriptionKey))
    && active.firstFactLanes.has(`${subscription.symbol}|TRADES`));
}

function emitSocketDiagnostic(
  active: ActiveSocket,
  eventType: string,
  now: () => number,
  details: Record<string, unknown> = {},
  timestampUtc?: string
): void {
  const evidence = active.evidence.event(eventType, details);
  if (evidence) emitDiagnostic(active.diagnosticSink, active.state, active.worker, active.cycleId, eventType, now, { attempt: active.attempt, ...evidence }, timestampUtc);
}

function emitDiagnostic(
  sink: WsSessionDiagnosticSink | undefined,
  state: Pick<MutableVenueSmokeState, "exchange" | "marketType">,
  worker: string,
  cycleId: string,
  eventType: string,
  now: () => number,
  details: Record<string, unknown> = {},
  timestampUtc?: string
): void {
  if (!sink) return;
  sink({
    event_type: eventType,
    timestamp_utc: timestampUtc ?? new Date(now()).toISOString(),
    venue: state.exchange,
    market: state.marketType,
    market_type: state.marketType,
    worker,
    cycle_id: cycleId,
    connection_id: cycleId,
    ...redactConnectionDiagnostic(details) as Record<string, unknown>
  });
}

function emitAvailableNormalizedTrades(events: readonly NormalizedTradeEvent[], sink: NormalizedTradeSink | undefined, now: () => number) {
  if (!sink) return;
  for (const event of events) {
    const availableMs = now();
    const availableAt = Number.isFinite(availableMs) ? new Date(availableMs).toISOString() : "";
    sink({ event, availableAt });
  }
}

function finalizeVenueState(state: MutableVenueSmokeState, finishedMs: number): WsLiveSmokeVenueReport {
  const finalBookQuality = state.builder.snapshots({ nowMs: finishedMs });
  const expectedSubscriptions = state.subscriptions.filter((subscription) => subscription.enabled).length;
  const activeSubscriptions = state.connected ? expectedSubscriptions : 0;
  const warnings = [
    ...binanceBootstrapWarnings(state),
    ...(state.normalizationErrors > 0 ? [`normalization errors observed: ${state.normalizationErrors}`] : []),
    ...(state.messagesReceived === 0 ? ["no WebSocket messages received during bounded smoke"] : []),
    ...(state.connectionErrors.length > 0 ? ["connection errors observed during bounded smoke"] : [])
  ];

  const venueDataQuality = buildVenueDataQualitySnapshot({
    exchange: state.exchange,
    marketType: state.marketType,
    symbols: state.symbols,
    source: state.messagesReceived > 0 ? "live" : "unavailable",
    websocketConnected: state.connected && state.connectionErrors.length === 0,
    connectionState: finalConnectionState(state),
    activeSubscriptions,
    expectedSubscriptions,
    lastHeartbeatAt: state.lastHeartbeatAt,
    latestBookAt: state.latestBookAt,
    latestTradeAt: state.latestTradeAt,
    latestTickerAt: state.latestTickerAt,
    reconnectCount: state.reconnects,
    restRecoveryCount: 0,
    rateLimited: false,
    missingFields: [],
    bookQuality: finalBookQuality,
    warnings,
    notes: state.notes,
    nowMs: finishedMs
  });

  return {
    exchange: state.exchange,
    marketType: state.marketType,
    symbols: [...state.symbols],
    connected: state.connected,
    connectionErrors: [...state.connectionErrors],
    subscribeAcks: state.subscribeAcks,
    subscriptionChannelsSent: [...state.subscriptionChannelsSent].sort(),
    subscriptionChannelsAcknowledged: [...state.subscriptionChannelsAcknowledged].sort(),
    subscriptionErrors: state.subscriptionErrors,
    transportInterruptions: state.transportInterruptions,
    messagesReceived: state.messagesReceived,
    bookMessagesNormalized: state.bookMessagesNormalized,
    tradeMessagesNormalized: state.tradeMessagesNormalized,
    normalizationErrors: state.normalizationErrors,
    sequenceGaps: state.sequenceGaps,
    crossedBooks: state.crossedBooks,
    staleBooks: state.staleBooks,
    reconnects: state.reconnects,
    restBootstrapRequests: state.restBootstrapRequests,
    restBootstrapSucceeded: state.restBootstrapSucceeded,
    restBootstrapFailed: state.restBootstrapFailed,
    bootstrapBufferedDeltas: state.bootstrapBufferedDeltas,
    bootstrapDroppedDeltas: state.bootstrapDroppedDeltas,
    bootstrapAlignedDeltas: state.bootstrapAlignedDeltas,
    bootstrapAlignmentFailures: state.bootstrapAlignmentFailures,
    finalBookQuality,
    venueDataQuality,
    notes: [...state.notes]
  };
}

function deribitSubscriptionForMessage(state: MutableVenueSmokeState, message: RecordLike): WsSubscriptionSpec | undefined {
  if (state.exchange !== "deribit") return undefined;
  return state.subscriptions.find((subscription) => {
    const payload = optionalRecord(subscription.payload);
    return payload?.id === message.id;
  });
}

function binanceBootstrapWarnings(state: MutableVenueSmokeState) {
  if (state.exchange !== "binance") return [];
  const expectedBootstraps = state.binanceBootstrapBySymbol?.size ?? 0;
  const warnings: string[] = [];

  if (expectedBootstraps > 0 && state.restBootstrapSucceeded < expectedBootstraps) {
    warnings.push(`Binance REST bootstrap succeeded for ${state.restBootstrapSucceeded}/${expectedBootstraps} symbols`);
  }
  if (state.bootstrapAlignmentFailures > 0) {
    warnings.push(`Binance buffered depth alignment failures: ${state.bootstrapAlignmentFailures}`);
  }
  if (expectedBootstraps > 0 && state.restBootstrapSucceeded > 0 && state.bootstrapAlignedDeltas === 0) {
    warnings.push("Binance REST snapshot bootstrap completed but no buffered diff depth delta aligned during this bounded smoke window");
  }

  return warnings;
}
function finalConnectionState(state: MutableVenueSmokeState): VenueDataQualitySnapshot["connectionState"] {
  if (state.connectionErrors.length > 0) return "degraded";
  if (state.connected) return "open";
  if (state.closed) return "closed";
  return "unavailable";
}

function buildGuardrails(maxRuntimeMs: number, maxMessages: number): WsLiveSmokeGuardrails {
  return {
    confirmEnvRequired: "CONFIRM_WS_LIVE_SMOKE=YES",
    ciOverrideRequired: "ALLOW_WS_SMOKE_IN_CI=YES",
    defaultMaxRuntimeMs: DEFAULT_WS_LIVE_SMOKE_RUNTIME_MS,
    hardMaxRuntimeMs: HARD_MAX_WS_LIVE_SMOKE_RUNTIME_MS,
    maxRuntimeMs,
    maxMessages,
    defaultSymbols: DEFAULT_WS_LIVE_SMOKE_SYMBOLS,
    defaultVenues: DEFAULT_WS_LIVE_SMOKE_VENUES,
    allowedVenues: DEFAULT_WS_LIVE_SMOKE_VENUES,
    privateApis: false,
    accountStreams: false,
    restBootstrap: true,
    rawPayloadPersistence: false,
    longRunningCollector: maxRuntimeMs > HARD_MAX_WS_LIVE_SMOKE_RUNTIME_MS
  };
}

function normalizeOperationalRuntimeMs(value: number | undefined): number {
  if (value === undefined || !Number.isFinite(value) || value <= 0) {
    return HARD_MAX_WS_LIVE_SMOKE_RUNTIME_MS;
  }
  return Math.min(Math.floor(value), 86_400_000);
}

function normalizeOperationalMaxMessages(value: number | undefined): number {
  if (value === undefined || !Number.isFinite(value) || value <= 0) {
    return Number.MAX_SAFE_INTEGER;
  }
  return Math.min(Math.floor(value), Number.MAX_SAFE_INTEGER);
}

function decodeJsonMessage(message: unknown): unknown {
  if (typeof message === "string") {
    return parseJsonOrText(message);
  }
  if (Buffer.isBuffer(message)) {
    return parseJsonOrText(message.toString("utf8"));
  }
  if (message instanceof ArrayBuffer) {
    return parseJsonOrText(Buffer.from(message).toString("utf8"));
  }
  if (ArrayBuffer.isView(message)) {
    return parseJsonOrText(Buffer.from(message.buffer, message.byteOffset, message.byteLength).toString("utf8"));
  }
  if (Array.isArray(message) && message.every((item) => Buffer.isBuffer(item))) {
    return parseJsonOrText(Buffer.concat(message).toString("utf8"));
  }
  if (typeof message === "object" && message !== null) {
    return message;
  }
  throw new Error("Unsupported WebSocket message type");
}

function parseJsonOrText(text: string): unknown {
  try {
    return JSON.parse(text);
  } catch {
    return text;
  }
}

function unwrapBinanceMessage(message: unknown) {
  const outer = asRecord(message);
  const data = typeof outer.data === "object" && outer.data !== null && !Array.isArray(outer.data) ? (outer.data as RecordLike) : outer;
  const stream = stringValue(outer.stream);
  return { data, stream };
}

function isBinanceDepthMessage(data: RecordLike, stream: string | null) {
  return stream?.includes("@depth") === true || data.e === "depthUpdate";
}

function isBinanceTradeMessage(data: RecordLike, stream: string | null) {
  return stream?.includes("@aggTrade") === true || data.e === "aggTrade";
}

function isBinanceContextMessage(data: RecordLike, stream: string | null) {
  return stream?.includes("@markPrice") === true || data.e === "markPriceUpdate";
}

function isOkxBookChannel(channel: string) {
  return channel.startsWith("books") || channel === "bbo-tbt";
}

function isBybitOrderBookTopic(topic: string) {
  return topic.startsWith("orderbook.");
}

function isBybitTradeTopic(topic: string) {
  return topic.startsWith("publicTrade.");
}

function isBitgetBookChannel(channel: string) {
  return channel.startsWith("books");
}

function isDeribitBookChannel(channel: string) {
  return channel.startsWith("book.");
}

function isDeribitTradeChannel(channel: string) {
  return channel.startsWith("trades.");
}

function asRecord(value: unknown): RecordLike {
  if (typeof value !== "object" || value === null || Array.isArray(value)) {
    throw new Error("Expected object payload");
  }
  return value as RecordLike;
}

function optionalRecord(value: unknown): RecordLike | null {
  if (typeof value !== "object" || value === null || Array.isArray(value)) return null;
  return value as RecordLike;
}

function stringValue(value: unknown) {
  if (typeof value === "string" || typeof value === "number") return String(value);
  return null;
}

function latestTimestamp(timestamps: readonly string[]) {
  const latest = timestamps
    .filter((timestamp) => Number.isFinite(Date.parse(timestamp)))
    .sort((left, right) => Date.parse(right) - Date.parse(left))[0];
  return latest ?? null;
}

function normalizeRequestedVenues(venues: readonly WsLiveSmokeVenue[] | undefined): WsLiveSmokeVenue[] {
  const requested = venues && venues.length > 0 ? venues : DEFAULT_WS_LIVE_SMOKE_VENUES;
  return [...new Set(requested)];
}

function normalizeRequestedSymbols(symbols: readonly string[] | undefined): string[] {
  const requested = symbols && symbols.length > 0 ? symbols : DEFAULT_WS_LIVE_SMOKE_SYMBOLS;
  return [...new Set(requested.map((symbol) => symbol.trim().toUpperCase()).filter(Boolean))];
}

function normalizeMaxMessages(value: number | undefined) {
  if (value === undefined || !Number.isFinite(value) || value <= 0) return DEFAULT_WS_LIVE_SMOKE_MAX_MESSAGES;
  return Math.max(1, Math.floor(value));
}

function venueNotes(exchange: WsLiveSmokeVenue) {
  if (exchange === "binance") {
    return [
      "Bounded public Binance USD-M Futures WebSocket smoke only.",
      "Bounded public REST snapshot bootstrap is used to align buffered diff depth deltas for local book smoke evidence.",
      "No private listen keys, account streams, orders, balances, positions, fills, or trading code are used."
    ];
  }

  if (exchange === "okx") {
    return [
      "Bounded public OKX swap WebSocket smoke only.",
      "OKX sequence and checksum fields are recorded when present, but Phase 6.6 does not validate CRC32 or promote the venue.",
      "No private account/order/trading channels, balances, positions, fills, or credentials are used."
    ];
  }

  if (exchange === "bybit") {
    return [
      "Bounded public Bybit linear perpetual WebSocket smoke only.",
      "Bybit orderbook update ids are recorded when present, but Phase 6.6 does not implement strict sequence recovery or promote the venue.",
      "No private account/order/trading channels, balances, positions, fills, or credentials are used."
    ];
  }

  if (exchange === "bitget") {
    return [
      "Bounded public Bitget USDT futures WebSocket smoke only.",
      "Bitget sequence and checksum fields are recorded when present, but Phase 6.7 does not validate CRC32, implement strict recovery, or promote the venue.",
      "No private account/order/trading channels, balances, positions, fills, or credentials are used."
    ];
  }

  if (exchange === "deribit") {
    return [
      "Bounded public Deribit WebSocket smoke only.",
      "Deribit change id fields are recorded when present, but Phase 6.7 does not implement strict sequence recovery or promote the venue.",
      "Deribit canonical symbols remain USDT-style while venueSymbol preserves native names such as BTC-PERPETUAL.",
      "No private account/order/trading channels, balances, positions, fills, or credentials are used."
    ];
  }

  return [
    "Bounded public Hyperliquid WebSocket smoke only.",
    "Hyperliquid l2Book is treated as snapshot-like with weaker gap detection than sequence-linked diff books.",
    "No private user streams, account data, orders, balances, positions, fills, or trading code are used."
  ];
}

function compactVenueError(venue: string, record: RecordLike) {
  const code = stringValue(record.code ?? record.ret_code) ?? "unknown";
  const message = stringValue(record.msg ?? record.ret_msg ?? record.conn_id) ?? "subscription error";
  return (venue + " " + code + " " + message).slice(0, 240);
}

function safeErrorMessage(error: unknown) {
  if (error instanceof Error && error.message) {
    return error.message.slice(0, 240);
  }
  if (typeof error === "string") {
    return error.slice(0, 240);
  }
  return "unknown websocket error";
}

function errorCode(error: unknown): string | number | null {
  const code = optionalRecord(error)?.code;
  return typeof code === "string" || typeof code === "number" ? code : null;
}

function closeReason(reason: unknown): string | null {
  if (typeof reason === "string") return reason || null;
  if (Buffer.isBuffer(reason)) return reason.toString("utf8") || null;
  return null;
}

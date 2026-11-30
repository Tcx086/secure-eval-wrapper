import { normalizationRejection } from "../normalization-rejection";
import { normalizeBinanceDepth, normalizeBinanceSnapshot, normalizeBybitBook, normalizeOkxBook } from "./normalizers";
import { BinanceL2Reconstructor, BybitL2Reconstructor, OkxL2Reconstructor } from "./reconstructors";
import { parseRawTranscript, replayExactTranscript } from "./replay";
import { L2Error, type ApplyResult, type ExactBookFact, type L2ReasonCode, type L2Symbol, type L2Venue, type TrustState, type TrustedBookView, type TrustedTopNBookView } from "./types";

export const MAX_L2_CANARY_RAW_FRAMES = 10_000;
export const MAX_L2_CANARY_TRANSCRIPT_BYTES = 32 * 1024 * 1024;
export const BINANCE_ALIGNMENT_WINDOW_MS = 250;

export type RestTextFetcher = (url: string) => Promise<{ rawText: string; receivedTime: string }>;

export interface L2CanaryConnectEvent {
  venue: L2Venue;
  cycleId: string;
  restEndpoint: string | null;
}

export interface L2CanaryRawFrame {
  venue: L2Venue;
  cycleId: string;
  receivedTime: string;
  payload: unknown;
}

export interface L2LiveCanaryTransport {
  sourceHealth?(): Array<{ venue: L2Venue; symbol: L2Symbol; live: boolean; lastBookFrameAt: number | null; lastLiveAt: number | null; currentCycleId?: string | null; currentCycleLastBookFrameAt?: number | null }>;
  onAttempt?(event: L2CanaryConnectEvent): void;
  onConnect(event: L2CanaryConnectEvent): void;
  onRawFrame(frame: L2CanaryRawFrame): void;
  onDisconnect(event: Pick<L2CanaryConnectEvent, "venue" | "cycleId">): void;
  report(): L2LiveCanaryReport;
}

export interface L2CanaryVenueReport {
  lastBookFrameAt: number | null;
  lastLiveAt: number | null;
  totalLiveMs: number;
  totalNonLiveMs: number;
  longestSourceGapMs: number;
  venue: L2Venue;
  symbol: L2Symbol;
  cycleIdsObserved: string[];
  connectionEstablished: boolean;
  subscriptionAcknowledged: boolean;
  rawFramesReceived: number;
  bookFramesObserved: number;
  normalizationAccepted: number;
  normalizationRejected: number;
  applyAccepted: number;
  applyRejected: number;
  rejectionReasons: Partial<Record<L2ReasonCode, number>>;
  trustTransitions: string[];
  firstLiveAt: string | null;
  timeToFirstLiveMs: number | null;
  liveEntries: number;
  trustLosses: number;
  resyncEntries: number;
  finalTrustState: TrustState;
  finalTrustedViewAvailable: boolean;
  finalBestBid: string | null;
  finalBestAsk: string | null;
  finalBidDepth: number;
  finalAskDepth: number;
  trustedFrameSamples: number;
  untrustedFrameSamples: number;
  trustedFrameRatio: number;
  postFirstLiveTrustedRatio: number;
  longestContinuousLiveMs: number;
  invalidDecimalFrames: number;
  duplicatePriceFrames: number;
  crossedBookFrames: number;
  causalViolations: number;
  cycleMismatches: number;
  sequenceMismatches: number;
  binanceBootstrapAttempts: number;
  binanceBootstrapSuccess: number;
  binanceBootstrapFailures: number;
  binanceDiscardedObsoleteDeltas: number;
  binanceAppliedBufferedDeltas: number;
  binanceResyncAttempts: number;
  binanceResyncSuccess: number;
  okxSnapshots: number;
  okxUpdates: number;
  okxSameSequenceHeartbeats: number;
  okxMaintenanceSequenceResets: number;
  okxSequenceMismatches: number;
  okxDeprecatedChecksumZero: number;
  okxDeprecatedChecksumNonZero: number;
  bybitSnapshots: number;
  bybitDeltas: number;
  bybitRestartSnapshotsU1: number;
  bybitUpdateIdNonAdvance: number;
  bybitCrossSequenceBackward: number;
  bybitTrustLosses: number;
}

export interface L2LiveCanaryReport {
  kind: "exact-l2-live-canary-v1";
  venues: L2CanaryVenueReport[];
  transcript: { enabled: boolean; rawFrames: number; bytes: number; truncated: boolean };
  replay: { validated: boolean; decisionCount: number; finalHash: string | null; error: string | null } | null;
}

interface VenueState extends Omit<L2CanaryVenueReport,
  "cycleIdsObserved" | "finalTrustState" | "finalTrustedViewAvailable" | "finalBestBid" | "finalBestAsk" |
  "finalBidDepth" | "finalAskDepth" | "trustedFrameRatio" | "postFirstLiveTrustedRatio" | "longestContinuousLiveMs"> {
  cycles: Set<string>;
  currentCycleId: string | null;
  currentCycleLastBookFrameAt: number | null;
  connectedAtMs: number | null;
  ordinal: number;
  processingPoints: number;
  postFirstLiveSamples: number;
  postFirstLiveTrustedSamples: number;
  firstLiveAtMs: number | null;
  liveStartedAtMs: number | null;
  longestLiveMs: number;
  lastTrustedView: TrustedBookView | null;
  binance: BinanceL2Reconstructor | null;
  okx: OkxL2Reconstructor | null;
  bybit: BybitL2Reconstructor | null;
  bootstrapRun: number;
  binanceRestEndpoint: string | null;
  coverageStartedAt: number | null;
  nonLiveStartedAt: number | null;
}

export interface L2LiveCanaryOptions {
  now?: () => number;
  restTextFetcher?: RestTextFetcher;
  captureTranscript?: boolean;
  retryDelayMs?: number;
  alignmentDelayMs?: number;
  symbol?: L2Symbol;
  factSink?: (event: { fact: ExactBookFact; result: ApplyResult; trust: TrustState; view: TrustedTopNBookView | null; fullView: () => TrustedBookView | null;
    diagnostic: { raw_payload_bytes: number; normalization_us: number; apply_us: number; trusted_topn_us: number } }) => void;
  controlSink?: (event: { venue: L2Venue; symbol: L2Symbol; cycleId: string; control: "connect" | "disconnect" | "bootstrap_start" | "bootstrap_complete"; at: number }) => void;
  rawSink?: (event: { venue: L2Venue; symbol: L2Symbol; cycleId: string; receivedTime: string; raw: string }) => void;
  diagnosticSink?: (event: Record<string, unknown>) => void;
  incidentSink?: (event: { venue: L2Venue; symbol: L2Symbol; reason: L2ReasonCode; at: number }) => void;
}

export class L2LiveCanarySession implements L2LiveCanaryTransport {
  private readonly diagnosticSink: L2LiveCanaryOptions["diagnosticSink"];
  private readonly now: () => number;
  private readonly restTextFetcher: RestTextFetcher;
  private readonly captureTranscript: boolean;
  private readonly retryDelayMs: number;
  private readonly alignmentDelayMs: number;
  private readonly symbol: L2Symbol;
  private readonly factSink: NonNullable<L2LiveCanaryOptions["factSink"]> | undefined;
  private readonly controlSink: NonNullable<L2LiveCanaryOptions["controlSink"]> | undefined;
  private readonly rawSink: NonNullable<L2LiveCanaryOptions["rawSink"]> | undefined;
  private readonly incidentSink: NonNullable<L2LiveCanaryOptions["incidentSink"]> | undefined;
  private readonly states = new Map<L2Venue, VenueState>();
  private readonly transcriptLines: string[] = [];
  private transcriptFrames = 0;
  private transcriptBytes = 0;
  private transcriptTruncated = false;

  constructor(options: L2LiveCanaryOptions = {}) {
    this.diagnosticSink = options.diagnosticSink;
    this.now = options.now ?? Date.now;
    this.restTextFetcher = options.restTextFetcher ?? fetchRestText;
    this.captureTranscript = options.captureTranscript ?? false;
    this.retryDelayMs = options.retryDelayMs ?? 100;
    this.alignmentDelayMs = Math.min(Math.max(options.alignmentDelayMs ?? BINANCE_ALIGNMENT_WINDOW_MS, 0), BINANCE_ALIGNMENT_WINDOW_MS);
    this.symbol = options.symbol ?? "BTCUSDT";
    this.factSink = options.factSink;
    this.controlSink = options.controlSink;
    this.rawSink = options.rawSink;
    this.incidentSink = options.incidentSink;
    if (this.captureTranscript) this.appendTranscript({ kind: "header", schemaVersion: 1, format: "exact-l2-raw-v1" }, false);
  }

  onAttempt(event: L2CanaryConnectEvent): void {
    const state = this.state(event.venue);
    state.cycles.add(event.cycleId);
    state.currentCycleLastBookFrameAt = null;
    state.coverageStartedAt ??= this.now();
    state.nonLiveStartedAt ??= this.now();
  }

  onConnect(event: L2CanaryConnectEvent): void {
    const state = this.state(event.venue);
    state.connectionEstablished = true;
    state.subscriptionAcknowledged ||= event.venue === "binance";
    state.currentCycleId = event.cycleId;
    state.currentCycleLastBookFrameAt = null;
    state.connectedAtMs = this.now();
    state.coverageStartedAt ??= state.connectedAtMs;
    state.nonLiveStartedAt ??= state.connectedAtMs;
    state.cycles.add(event.cycleId);
    state.binanceRestEndpoint = event.restEndpoint;
    state.bootstrapRun += 1;
    this.appendControl(event.venue, event.cycleId, "connect");
    if (event.venue === "binance") {
      if (!event.restEndpoint) {
        this.reject(state, "PROTOCOL_VIOLATION");
        return;
      }
      void this.bootstrapBinance(state, event.cycleId, event.restEndpoint, false, state.bootstrapRun);
    }
  }

  onRawFrame(frame: L2CanaryRawFrame): void {
    const state = this.state(frame.venue);
    state.rawFramesReceived += 1;
    let rawText: string;
    try {
      rawText = webSocketPayloadToUtf8Text(frame.payload);
    } catch (error) {
      this.reject(state, reasonOf(error));
      return;
    }

    const classification = classifyFrame(frame.venue, rawText, this.symbol);
    if (classification.acknowledged) state.subscriptionAcknowledged = true;
    if (!classification.book) return;
    if (state.lastBookFrameAt !== null) state.longestSourceGapMs = Math.max(state.longestSourceGapMs, Number(frame.receivedTime) - state.lastBookFrameAt);
    state.lastBookFrameAt = Number(frame.receivedTime);
    if (state.currentCycleId === frame.cycleId) state.currentCycleLastBookFrameAt = Number(frame.receivedTime);
    this.rawSink?.({ venue: frame.venue, symbol: this.symbol, cycleId: frame.cycleId, receivedTime: frame.receivedTime, raw: rawText });
    state.bookFramesObserved += 1;
    const ordinal = String(++state.ordinal);
    let fact: ExactBookFact;
    let availableTime: string;
    const normalizationStarted = process.hrtime.bigint();
    try {
      const options = { cycleId: frame.cycleId, receivedTime: frame.receivedTime, localFrameOrdinal: ordinal };
      fact = frame.venue === "binance"
        ? normalizeBinanceDepth(rawText, options)
        : frame.venue === "okx"
          ? normalizeOkxBook(rawText, options)
          : normalizeBybitBook(rawText, options);
      availableTime = String(Math.max(Number(frame.receivedTime), this.now()));
      fact = { ...fact, availableTime };
      state.normalizationAccepted += 1;
    } catch (error) {
      availableTime = String(Math.max(Number(frame.receivedTime), this.now()));
      state.normalizationRejected += 1;
      this.diagnosticSink?.({ event_type: "NORMALIZATION_REJECTED", venue: frame.venue, market_type: "perpetual", symbol: this.symbol,
        cycle_id: frame.cycleId, normalization_count: state.normalizationRejected, ...normalizationRejection(frame.payload, error, new Date(Number(frame.receivedTime)).toISOString()) });
      const reason = reasonOf(error);
      this.reject(state, reason);
      this.incidentSink?.({ venue: frame.venue, symbol: this.symbol, reason, at: Number(availableTime) });
      this.appendFrame(frame.venue, frame.cycleId, ordinal, frame.receivedTime, availableTime, "websocket", rawText);
      return;
    }
    const normalizationUs = Number(process.hrtime.bigint() - normalizationStarted) / 1_000;

    this.appendFrame(frame.venue, frame.cycleId, ordinal, frame.receivedTime, availableTime, "websocket", rawText);
    this.countVenueFact(state, fact);
    const applyStarted = process.hrtime.bigint();
    const result = this.applyWebSocketFact(state, fact);
    const applyUs = Number(process.hrtime.bigint() - applyStarted) / 1_000;
    this.recordApply(state, result, Number(availableTime));
    const topNStarted = process.hrtime.bigint();
    const view = this.recordProcessingPoint(state);
    const topNUs = Number(process.hrtime.bigint() - topNStarted) / 1_000;
    this.emitFact(fact, result, view, { raw_payload_bytes: Buffer.byteLength(rawText), normalization_us: normalizationUs, apply_us: applyUs, trusted_topn_us: topNUs });

    if (frame.venue === "binance" && result.reason === "SEQUENCE_MISMATCH" && state.currentCycleId === frame.cycleId) {
      const endpoint = state.binanceRestEndpoint;
      if (!endpoint) {
        this.reject(state, "PROTOCOL_VIOLATION");
        return;
      }
      state.bootstrapRun += 1;
      void this.bootstrapBinance(state, frame.cycleId, endpoint, true, state.bootstrapRun);
    }
  }

  onDisconnect(event: Pick<L2CanaryConnectEvent, "venue" | "cycleId">): void {
    const state = this.state(event.venue);
    if (state.currentCycleId !== event.cycleId) return;
    const at = this.now();
    const result = state.binance?.disconnect() ?? state.okx?.disconnect() ?? state.bybit!.disconnect();
    this.recordApply(state, result, at, false);
    state.currentCycleId = null;
    state.bootstrapRun += 1;
    this.appendControl(event.venue, event.cycleId, "disconnect");
  }

  report(): L2LiveCanaryReport {
    return {
      kind: "exact-l2-live-canary-v1",
      venues: [...this.states.values()].map((state) => this.venueReport(state)),
      transcript: {
        enabled: this.captureTranscript,
        rawFrames: this.transcriptFrames,
        bytes: this.transcriptBytes,
        truncated: this.transcriptTruncated
      },
      replay: this.validateTranscript()
    };
  }

  sourceHealth() {
    return [...this.states.values()].map((state) => ({ venue: state.venue, symbol: state.symbol,
      live: (state.binance?.book ?? state.okx?.book ?? state.bybit!.book).trust === "LIVE",
      currentCycleId: state.currentCycleId, currentCycleLastBookFrameAt: state.currentCycleLastBookFrameAt,
      lastBookFrameAt: state.lastBookFrameAt, lastLiveAt: state.lastLiveAt }));
  }

  private validateTranscript(): L2LiveCanaryReport["replay"] {
    if (!this.captureTranscript) return null;
    try {
      const replay = replayExactTranscript(parseRawTranscript(this.transcriptText()));
      return { validated: true, decisionCount: replay.decisions.length, finalHash: replay.finalHash, error: null };
    } catch (error) {
      return { validated: false, decisionCount: 0, finalHash: null, error: error instanceof Error ? error.message : String(error) };
    }
  }

  transcriptText(): string {
    return this.transcriptLines.length === 0 ? "" : `${this.transcriptLines.join("\n")}\n`;
  }

  private async bootstrapBinance(state: VenueState, cycleId: string, endpoint: string, resync: boolean, run: number): Promise<void> {
    const maxAttempts = resync ? Math.max(0, 2 - state.binanceResyncAttempts) : 2;
    for (let attempt = 0; attempt < maxAttempts; attempt += 1) {
      if (state.currentCycleId !== cycleId || state.bootstrapRun !== run) return;
      if (attempt > 0 && this.retryDelayMs > 0) await delay(this.retryDelayMs);
      if (state.currentCycleId !== cycleId || state.bootstrapRun !== run) return;
      state.binance!.startBootstrap(cycleId);
      this.recordKernelTransitions(state, this.now());
      state.binanceBootstrapAttempts += 1;
      if (resync) state.binanceResyncAttempts += 1;
      this.appendControl("binance", cycleId, "bootstrap_start");
      let snapshotRaw: { rawText: string; receivedTime: string } | undefined;
      try {
        snapshotRaw = await this.restTextFetcher(endpoint);
        if (state.currentCycleId !== cycleId || state.bootstrapRun !== run) return;
        const ordinal = String(++state.ordinal);
        const normalizationStarted = process.hrtime.bigint();
        let snapshot = normalizeBinanceSnapshot(snapshotRaw.rawText, {
          cycleId,
          receivedTime: snapshotRaw.receivedTime,
          localFrameOrdinal: ordinal,
          venueSymbol: this.symbol
        });
        const availableTime = String(Math.max(Number(snapshotRaw.receivedTime), this.now()));
        snapshot = { ...snapshot, availableTime };
        const normalizationUs = Number(process.hrtime.bigint() - normalizationStarted) / 1_000;
        state.normalizationAccepted += 1;
        this.appendFrame("binance", cycleId, ordinal, snapshotRaw.receivedTime, availableTime, "rest", snapshotRaw.rawText);
        if (this.alignmentDelayMs > 0) await delay(this.alignmentDelayMs);
        if (state.currentCycleId !== cycleId || state.bootstrapRun !== run) return;
        const before = state.binance!.book.trust;
        const applyStarted = process.hrtime.bigint();
        const result = state.binance!.bootstrap(snapshot);
        const applyUs = Number(process.hrtime.bigint() - applyStarted) / 1_000;
        const apply: ApplyResult = { accepted: result.accepted, reason: result.reason, trustBefore: before, trustAfter: state.binance!.book.trust };
        state.binanceDiscardedObsoleteDeltas += result.discardedObsolete;
        state.binanceAppliedBufferedDeltas += result.appliedBuffered;
        this.recordApply(state, apply, Number(availableTime));
        const topNStarted = process.hrtime.bigint();
        const view = this.recordProcessingPoint(state);
        const topNUs = Number(process.hrtime.bigint() - topNStarted) / 1_000;
        this.emitFact(snapshot, apply, view, { raw_payload_bytes: Buffer.byteLength(snapshotRaw.rawText), normalization_us: normalizationUs, apply_us: applyUs, trusted_topn_us: topNUs });
        if (result.accepted) {
          state.binanceBootstrapSuccess += 1;
          if (resync) state.binanceResyncSuccess += 1;
          this.appendControl("binance", cycleId, "bootstrap_complete");
          return;
        }
        state.binanceBootstrapFailures += 1;
      } catch (error) {
        if (state.currentCycleId !== cycleId || state.bootstrapRun !== run) return;
        state.binanceBootstrapFailures += 1;
        state.normalizationRejected += 1;
        this.diagnosticSink?.({ event_type: "NORMALIZATION_REJECTED", venue: "binance", market_type: "perpetual", symbol: this.symbol,
          cycle_id: cycleId, source: "rest", normalization_count: state.normalizationRejected,
          ...normalizationRejection(snapshotRaw?.rawText ?? "", error, new Date(Number(snapshotRaw?.receivedTime ?? this.now())).toISOString()) });
        const reason = reasonOf(error);
        this.reject(state, reason);
        this.incidentSink?.({ venue: "binance", symbol: this.symbol, reason, at: this.now() });
      }
    }
  }

  private applyWebSocketFact(state: VenueState, fact: ExactBookFact): ApplyResult {
    if (state.binance) return state.binance.pushDelta(fact);
    if (state.okx) return state.okx.apply(fact);
    return state.bybit!.apply(fact);
  }

  private countVenueFact(state: VenueState, fact: ExactBookFact): void {
    if (fact.integrity.venue === "okx") {
      if (fact.eventType === "snapshot") state.okxSnapshots += 1;
      else state.okxUpdates += 1;
      if (fact.eventType === "delta" && fact.integrity.seqId === fact.integrity.prevSeqId && fact.bids.length === 0 && fact.asks.length === 0) {
        state.okxSameSequenceHeartbeats += 1;
      }
      if (fact.eventType === "delta" && BigInt(fact.integrity.seqId) < BigInt(fact.integrity.prevSeqId)) state.okxMaintenanceSequenceResets += 1;
      if (fact.integrity.deprecatedChecksum === "0") state.okxDeprecatedChecksumZero += 1;
      else if (fact.integrity.deprecatedChecksum !== undefined) state.okxDeprecatedChecksumNonZero += 1;
    }
    if (fact.integrity.venue === "bybit") {
      const previous = state.bybit!.book.view()?.latestNativeIntegrity;
      if (fact.eventType === "snapshot") state.bybitSnapshots += 1;
      else state.bybitDeltas += 1;
      if (fact.integrity.updateId === "1") state.bybitRestartSnapshotsU1 += 1;
      if (fact.eventType === "delta" && previous?.venue === "bybit") {
        if (BigInt(fact.integrity.updateId) <= BigInt(previous.updateId)) state.bybitUpdateIdNonAdvance += 1;
        if (BigInt(fact.integrity.crossSequence) < BigInt(previous.crossSequence)) state.bybitCrossSequenceBackward += 1;
      }
    }
  }

  private recordApply(state: VenueState, result: ApplyResult, atMs: number, count = true): void {
    if (count) {
      if (result.accepted) state.applyAccepted += 1;
      else {
        state.applyRejected += 1;
        if (result.reason) this.reject(state, result.reason);
      }
    }
    this.recordKernelTransitions(state, atMs);
  }

  private recordKernelTransitions(state: VenueState, atMs: number): void {
    const transitions = (state.binance?.book ?? state.okx?.book ?? state.bybit!.book).trustTransitions;
    while (state.trustTransitions.length < transitions.length) {
      const transition = transitions[state.trustTransitions.length]!;
      state.trustTransitions.push(`${transition}@${new Date(atMs).toISOString()}`);
      const [from, to] = transition.split("->") as [TrustState, TrustState];
      if (to === "LIVE") {
        if (state.nonLiveStartedAt !== null) {
          state.longestSourceGapMs = Math.max(state.longestSourceGapMs, atMs - state.nonLiveStartedAt);
          state.nonLiveStartedAt = null;
        }
        state.lastLiveAt = atMs;
        state.liveEntries += 1;
        state.firstLiveAtMs ??= atMs;
        state.firstLiveAt ??= new Date(atMs).toISOString();
        state.timeToFirstLiveMs ??= state.connectedAtMs === null ? null : Math.max(0, atMs - state.connectedAtMs);
        state.liveStartedAtMs = atMs;
      }
      if (from === "LIVE" && to !== "LIVE") {
        state.totalLiveMs += state.liveStartedAtMs === null ? 0 : Math.max(0, atMs - state.liveStartedAtMs);
        state.nonLiveStartedAt = atMs;
        state.trustLosses += 1;
        if (state.venue === "bybit") state.bybitTrustLosses += 1;
        if (state.liveStartedAtMs !== null) state.longestLiveMs = Math.max(state.longestLiveMs, atMs - state.liveStartedAtMs);
        state.liveStartedAtMs = null;
      }
      if (to === "RESYNCING" && state.firstLiveAtMs !== null) state.resyncEntries += 1;
    }
  }

  private recordProcessingPoint(state: VenueState): TrustedTopNBookView | null {
    const view = (state.binance?.book ?? state.okx?.book ?? state.bybit!.book).topNView(10);
    state.processingPoints += 1;
    if (view) {
      state.trustedFrameSamples += 1;
      state.lastTrustedView = view;
    } else state.untrustedFrameSamples += 1;
    if (state.firstLiveAtMs !== null) {
      state.postFirstLiveSamples += 1;
      if (view) state.postFirstLiveTrustedSamples += 1;
    }
    return view;
  }

  private reject(state: VenueState, reason: L2ReasonCode): void {
    state.rejectionReasons[reason] = (state.rejectionReasons[reason] ?? 0) + 1;
    if (reason === "INVALID_DECIMAL" || reason === "INVALID_PRICE" || reason === "INVALID_SIZE") state.invalidDecimalFrames += 1;
    if (reason === "DUPLICATE_PRICE_IN_FRAME") state.duplicatePriceFrames += 1;
    if (reason === "CROSSED_BOOK") state.crossedBookFrames += 1;
    if (reason === "CAUSAL_TIME_VIOLATION") state.causalViolations += 1;
    if (reason === "CYCLE_MISMATCH") state.cycleMismatches += 1;
    if (reason === "SEQUENCE_MISMATCH") {
      state.sequenceMismatches += 1;
      if (state.venue === "okx") state.okxSequenceMismatches += 1;
    }
  }

  private state(venue: L2Venue): VenueState {
    const existing = this.states.get(venue);
    if (existing) return existing;
    const state = createVenueState(venue, this.symbol);
    this.states.set(venue, state);
    return state;
  }

  private venueReport(state: VenueState): L2CanaryVenueReport {
    const book = state.binance?.book ?? state.okx?.book ?? state.bybit!.book;
    const currentView = book.view();
    const view = currentView ?? state.lastTrustedView;
    const liveMs = state.liveStartedAtMs === null ? state.longestLiveMs : Math.max(state.longestLiveMs, this.now() - state.liveStartedAtMs);
    const totalLiveMs = state.totalLiveMs + (state.liveStartedAtMs === null ? 0 : Math.max(0, this.now() - state.liveStartedAtMs));
    return {
      ...state,
      totalLiveMs,
      totalNonLiveMs: Math.max(0, this.now() - (state.coverageStartedAt ?? this.now()) - totalLiveMs),
      longestSourceGapMs: Math.max(state.longestSourceGapMs, state.nonLiveStartedAt === null ? 0 : this.now() - state.nonLiveStartedAt),
      cycleIdsObserved: [...state.cycles],
      finalTrustState: book.trust,
      finalTrustedViewAvailable: currentView !== null,
      finalBestBid: view?.bestBid.priceText ?? null,
      finalBestAsk: view?.bestAsk.priceText ?? null,
      finalBidDepth: view?.bidDepth ?? 0,
      finalAskDepth: view?.askDepth ?? 0,
      trustedFrameRatio: ratio(state.trustedFrameSamples, state.processingPoints),
      postFirstLiveTrustedRatio: ratio(state.postFirstLiveTrustedSamples, state.postFirstLiveSamples),
      longestContinuousLiveMs: liveMs,
      cycles: undefined,
      currentCycleId: undefined,
      connectedAtMs: undefined,
      ordinal: undefined,
      processingPoints: undefined,
      postFirstLiveSamples: undefined,
      postFirstLiveTrustedSamples: undefined,
      firstLiveAtMs: undefined,
      liveStartedAtMs: undefined,
      longestLiveMs: undefined,
      lastTrustedView: undefined,
      binance: undefined,
      okx: undefined,
      bybit: undefined,
      bootstrapRun: undefined,
      binanceRestEndpoint: undefined
    } as L2CanaryVenueReport;
  }

  private appendControl(venue: L2Venue, cycleId: string, control: "connect" | "disconnect" | "bootstrap_start" | "bootstrap_complete"): void {
    const at = this.now();
    this.appendTranscript({ kind: "control", venue, cycleId, control, at: String(at) }, false);
    this.controlSink?.({ venue, symbol: this.symbol, cycleId, control, at });
  }

  private emitFact(fact: ExactBookFact, result: ApplyResult, view: TrustedTopNBookView | null,
                   diagnostic = { raw_payload_bytes: 0, normalization_us: 0, apply_us: 0, trusted_topn_us: 0 }): void {
    const book = this.state(fact.venue).binance?.book ?? this.state(fact.venue).okx?.book ?? this.state(fact.venue).bybit!.book;
    this.factSink?.({ fact, result, trust: book.trust, view, fullView: () => book.view(), diagnostic });
  }

  private appendFrame(venue: L2Venue, cycleId: string, localFrameOrdinal: string, receivedTime: string, availableTime: string, source: "websocket" | "rest", rawJsonPayload: string): void {
    this.appendTranscript({ kind: "frame", venue, source, cycleId, localFrameOrdinal, receivedTime, availableTime, rawJsonPayload }, true);
  }

  private appendTranscript(record: Record<string, unknown>, frame: boolean): void {
    if (!this.captureTranscript || this.transcriptTruncated) return;
    const line = JSON.stringify(record);
    const bytes = Buffer.byteLength(`${line}\n`, "utf8");
    if ((frame && this.transcriptFrames >= MAX_L2_CANARY_RAW_FRAMES) || this.transcriptBytes + bytes > MAX_L2_CANARY_TRANSCRIPT_BYTES) {
      this.transcriptTruncated = true;
      return;
    }
    this.transcriptLines.push(line);
    this.transcriptBytes += bytes;
    if (frame) this.transcriptFrames += 1;
  }
}

export async function fetchRestText(url: string): Promise<{ rawText: string; receivedTime: string }> {
  const response = await fetch(url, { headers: { accept: "application/json" } });
  if (!response.ok) throw new Error(`Binance REST bootstrap failed with HTTP ${response.status}`);
  const rawText = await response.text();
  return { rawText, receivedTime: String(Date.now()) };
}

export function webSocketPayloadToUtf8Text(payload: unknown): string {
  if (typeof payload === "string") return payload;
  if (Buffer.isBuffer(payload)) return payload.toString("utf8");
  if (payload instanceof ArrayBuffer) return Buffer.from(payload).toString("utf8");
  if (ArrayBuffer.isView(payload)) return Buffer.from(payload.buffer, payload.byteOffset, payload.byteLength).toString("utf8");
  if (Array.isArray(payload) && payload.every((part) => Buffer.isBuffer(part))) return Buffer.concat(payload).toString("utf8");
  throw new L2Error("PROTOCOL_VIOLATION", "Unsupported WebSocket text payload type");
}

export function renderL2LiveCanaryMarkdown(report: L2LiveCanaryReport): string {
  const rows = report.venues.map((venue) =>
    `| ${venue.venue} | ${venue.connectionEstablished ? "yes" : "no"} | ${venue.bookFramesObserved} | ${venue.liveEntries} | ${venue.timeToFirstLiveMs ?? "n/a"} | ${venue.finalTrustState} | ${venue.finalBestBid ?? "n/a"} | ${venue.finalBestAsk ?? "n/a"} | ${(venue.postFirstLiveTrustedRatio * 100).toFixed(4)}% |`
  );
  return [
    "# Exact L2 Live Canary",
    "",
    "| Venue | Connected | Book frames | LIVE entries | First LIVE ms | Final trust | Best bid | Best ask | Post-first-LIVE trusted |",
    "| --- | ---: | ---: | ---: | ---: | --- | ---: | ---: | ---: |",
    ...rows,
    "",
    `Transcript: ${report.transcript.enabled ? `${report.transcript.rawFrames} frames, ${report.transcript.bytes} bytes` : "disabled"}; truncated=${report.transcript.truncated}.`,
    ""
  ].join("\n");
}

function createVenueState(venue: L2Venue, symbol: L2Symbol): VenueState {
  return {
    lastBookFrameAt: null, lastLiveAt: null, totalLiveMs: 0, totalNonLiveMs: 0, longestSourceGapMs: 0,
    coverageStartedAt: null, nonLiveStartedAt: null,
    venue,
    symbol,
    connectionEstablished: false,
    subscriptionAcknowledged: false,
    rawFramesReceived: 0,
    bookFramesObserved: 0,
    normalizationAccepted: 0,
    normalizationRejected: 0,
    applyAccepted: 0,
    applyRejected: 0,
    rejectionReasons: {},
    trustTransitions: [],
    firstLiveAt: null,
    timeToFirstLiveMs: null,
    liveEntries: 0,
    trustLosses: 0,
    resyncEntries: 0,
    trustedFrameSamples: 0,
    untrustedFrameSamples: 0,
    invalidDecimalFrames: 0,
    duplicatePriceFrames: 0,
    crossedBookFrames: 0,
    causalViolations: 0,
    cycleMismatches: 0,
    sequenceMismatches: 0,
    binanceBootstrapAttempts: 0,
    binanceBootstrapSuccess: 0,
    binanceBootstrapFailures: 0,
    binanceDiscardedObsoleteDeltas: 0,
    binanceAppliedBufferedDeltas: 0,
    binanceResyncAttempts: 0,
    binanceResyncSuccess: 0,
    okxSnapshots: 0,
    okxUpdates: 0,
    okxSameSequenceHeartbeats: 0,
    okxMaintenanceSequenceResets: 0,
    okxSequenceMismatches: 0,
    okxDeprecatedChecksumZero: 0,
    okxDeprecatedChecksumNonZero: 0,
    bybitSnapshots: 0,
    bybitDeltas: 0,
    bybitRestartSnapshotsU1: 0,
    bybitUpdateIdNonAdvance: 0,
    bybitCrossSequenceBackward: 0,
    bybitTrustLosses: 0,
    cycles: new Set(),
    currentCycleId: null,
    currentCycleLastBookFrameAt: null,
    connectedAtMs: null,
    ordinal: 0,
    processingPoints: 0,
    postFirstLiveSamples: 0,
    postFirstLiveTrustedSamples: 0,
    firstLiveAtMs: null,
    liveStartedAtMs: null,
    longestLiveMs: 0,
    lastTrustedView: null,
    binance: venue === "binance" ? new BinanceL2Reconstructor() : null,
    okx: venue === "okx" ? new OkxL2Reconstructor() : null,
    bybit: venue === "bybit" ? new BybitL2Reconstructor() : null,
    bootstrapRun: 0,
    binanceRestEndpoint: null
  };
}

function classifyFrame(venue: L2Venue, rawText: string, symbol: L2Symbol): { book: boolean; acknowledged: boolean } {
  try {
    const parsed = JSON.parse(rawText) as Record<string, unknown>;
    if (venue === "binance") {
      const data = typeof parsed.data === "object" && parsed.data !== null ? parsed.data as Record<string, unknown> : parsed;
      return { book: (data.e === "depthUpdate" || (typeof parsed.stream === "string" && parsed.stream.includes("@depth"))) && data.s === symbol, acknowledged: false };
    }
    if (venue === "okx") {
      const arg = typeof parsed.arg === "object" && parsed.arg !== null ? parsed.arg as Record<string, unknown> : {};
      return { book: arg.channel === "books" && arg.instId === venueSymbol(venue, symbol) && parsed.event !== "subscribe" && parsed.event !== "error", acknowledged: parsed.event === "subscribe" && arg.channel === "books" && arg.instId === venueSymbol(venue, symbol) };
    }
    return { book: parsed.topic === `orderbook.50.${symbol}`, acknowledged: parsed.op === "subscribe" && parsed.success !== false };
  } catch {
    return { book: rawText !== "pong", acknowledged: false };
  }
}

function venueSymbol(venue: L2Venue, symbol: L2Symbol): ExactBookFact["venueSymbol"] {
  return venue === "okx" ? (symbol === "BTCUSDT" ? "BTC-USDT-SWAP" : "ETH-USDT-SWAP") : symbol;
}

function reasonOf(error: unknown): L2ReasonCode {
  return error instanceof L2Error ? error.code : "PROTOCOL_VIOLATION";
}

function ratio(numerator: number, denominator: number): number {
  return denominator === 0 ? 0 : numerator / denominator;
}

function delay(ms: number): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

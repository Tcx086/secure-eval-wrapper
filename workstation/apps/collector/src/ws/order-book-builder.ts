import type { ExchangeName, L2Level, MarketType, NormalizedBookEvent, OrderBookQualitySnapshot } from "@oml/shared";

export interface OrderBookBuilderOptions {
  freshnessBudgetMs?: number;
  maxLevels?: number;
  nowMs?: number;
}

interface BookState {
  exchange: ExchangeName;
  marketType: MarketType;
  symbol: string;
  bids: Map<number, number>;
  asks: Map<number, number>;
  sequence: string | number | null;
  previousSequence: string | number | null;
  checksum: string | number | null;
  checksumValid: boolean | null;
  lastEventAt: string | null;
  lastRestSnapshotAt: string | null;
  lastRecoveryAt: string | null;
  recoveryCount: number;
  droppedEventCount: number;
  lastSequenceGap: boolean;
  lastInvalidLevel: boolean;
}

const defaultFreshnessBudgetMs = 5_000;
const defaultMaxLevels = 1000;

export class LocalOrderBookBuilder {
  private readonly books = new Map<string, BookState>();

  constructor(private readonly options: OrderBookBuilderOptions = {}) {}

  apply(event: NormalizedBookEvent, options: OrderBookBuilderOptions = {}): OrderBookQualitySnapshot {
    const state = this.ensureState(event);
    const sequenceGap = detectSequenceGap(state, event);
    if (sequenceGap) {
      state.lastSequenceGap = true;
      state.lastInvalidLevel = false;
      state.recoveryCount += 1;
      state.droppedEventCount += 1;
      state.lastRecoveryAt = event.receivedAt;
      return this.snapshotFor(event.exchange, event.marketType, event.symbol, options);
    }

    const previousDroppedCount = state.droppedEventCount;
    const bids = sanitizeLevels(event.bids, state);
    const asks = sanitizeLevels(event.asks, state);
    state.lastInvalidLevel = state.droppedEventCount > previousDroppedCount;

    if (event.eventType === "snapshot") {
      state.bids = levelsToMap(bids);
      state.asks = levelsToMap(asks);
      state.lastSequenceGap = false;
    } else {
      applyDelta(state.bids, bids);
      applyDelta(state.asks, asks);
      state.lastSequenceGap = sequenceGap;
    }

    trimBook(state, options.maxLevels ?? this.options.maxLevels ?? defaultMaxLevels);

    state.previousSequence = event.previousSequence;
    state.sequence = event.sequence ?? state.sequence;
    state.checksum = event.checksum;
    state.checksumValid = event.checksum === null ? null : state.checksumValid;
    state.lastEventAt = event.timestamp;

    if (event.source === "rest" || event.isBootstrap) {
      state.lastRestSnapshotAt = event.timestamp;
    }
    if (sequenceGap || event.isRecovery) {
      state.recoveryCount += 1;
      state.lastRecoveryAt = event.receivedAt;
    }

    return this.snapshotFor(event.exchange, event.marketType, event.symbol, options);
  }

  snapshotFor(exchange: ExchangeName, marketType: MarketType, symbol: string, options: OrderBookBuilderOptions = {}): OrderBookQualitySnapshot {
    const state = this.books.get(bookKey(exchange, marketType, symbol));
    const timestamp = new Date(options.nowMs ?? this.options.nowMs ?? Date.now()).toISOString();

    if (!state) {
      return {
        exchange,
        marketType,
        symbol,
        timestamp,
        status: "unavailable",
        bestBid: null,
        bestAsk: null,
        midPrice: null,
        spreadBps: null,
        bidLevels: 0,
        askLevels: 0,
        sequence: null,
        previousSequence: null,
        checksum: null,
        checksumValid: null,
        sequenceGap: false,
        crossedBook: false,
        staleMs: 0,
        lastEventAt: null,
        lastRestSnapshotAt: null,
        lastRecoveryAt: null,
        recoveryCount: 0,
        droppedEventCount: 0,
        reasonCodes: ["book_unavailable"],
        notes: []
      };
    }

    return qualityFromState(state, {
      ...this.options,
      ...options
    });
  }

  snapshots(options: OrderBookBuilderOptions = {}) {
    return [...this.books.values()].map((state) => qualityFromState(state, { ...this.options, ...options }));
  }

  reset() {
    this.books.clear();
  }

  private ensureState(event: NormalizedBookEvent) {
    const key = bookKey(event.exchange, event.marketType, event.symbol);
    const existing = this.books.get(key);
    if (existing) return existing;

    const state: BookState = {
      exchange: event.exchange,
      marketType: event.marketType,
      symbol: event.symbol,
      bids: new Map(),
      asks: new Map(),
      sequence: null,
      previousSequence: null,
      checksum: null,
      checksumValid: null,
      lastEventAt: null,
      lastRestSnapshotAt: null,
      lastRecoveryAt: null,
      recoveryCount: 0,
      droppedEventCount: 0,
      lastSequenceGap: false,
      lastInvalidLevel: false
    };
    this.books.set(key, state);
    return state;
  }
}

export function buildOrderBookQualitySnapshot(event: NormalizedBookEvent, options: OrderBookBuilderOptions = {}) {
  return new LocalOrderBookBuilder(options).apply(event, options);
}

function bookKey(exchange: ExchangeName, marketType: MarketType, symbol: string) {
  return `${exchange}:${marketType}:${symbol}`;
}

function sanitizeLevels(levels: NormalizedBookEvent["bids"], state: BookState): L2Level[] {
  const valid: L2Level[] = [];
  for (const level of levels) {
    if (isValidLevel(level)) {
      valid.push(level);
    } else {
      state.droppedEventCount += 1;
    }
  }
  return valid;
}

function isValidLevel(level: unknown): level is L2Level {
  if (typeof level !== "object" || level === null || Array.isArray(level)) return false;
  const candidate = level as Partial<L2Level>;
  return (
    typeof candidate.price === "number" &&
    Number.isFinite(candidate.price) &&
    candidate.price > 0 &&
    typeof candidate.size === "number" &&
    Number.isFinite(candidate.size) &&
    candidate.size >= 0
  );
}

function levelsToMap(levels: NormalizedBookEvent["bids"]) {
  const map = new Map<number, number>();
  for (const level of levels) {
    if (level.size > 0) {
      map.set(level.price, level.size);
    }
  }
  return map;
}

function applyDelta(side: Map<number, number>, levels: NormalizedBookEvent["bids"]) {
  for (const level of levels) {
    if (level.size === 0) {
      side.delete(level.price);
    } else if (level.size > 0) {
      side.set(level.price, level.size);
    }
  }
}

function trimBook(state: BookState, maxLevels: number) {
  const cappedMaxLevels = Math.max(0, Math.floor(maxLevels));
  state.bids = new Map([...state.bids.entries()].sort((left, right) => right[0] - left[0]).slice(0, cappedMaxLevels));
  state.asks = new Map([...state.asks.entries()].sort((left, right) => left[0] - right[0]).slice(0, cappedMaxLevels));
}

function detectSequenceGap(state: BookState, event: NormalizedBookEvent) {
  if (event.exchange !== "binance" || event.eventType !== "delta" || state.sequence === null) {
    return false;
  }

  if (event.previousSequence !== null) {
    return String(event.previousSequence) !== String(state.sequence);
  }

  const first = Number(event.firstSequence);
  const current = Number(state.sequence);
  if (Number.isFinite(first) && Number.isFinite(current)) {
    return first > current + 1;
  }

  return false;
}

function qualityFromState(state: BookState, options: OrderBookBuilderOptions): OrderBookQualitySnapshot {
  const nowMs = options.nowMs ?? Date.now();
  const timestamp = new Date(nowMs).toISOString();
  const freshnessBudgetMs = options.freshnessBudgetMs ?? defaultFreshnessBudgetMs;
  const bestBid = firstPrice(state.bids);
  const bestAsk = firstPrice(state.asks);
  const midPrice = bestBid !== null && bestAsk !== null ? (bestBid + bestAsk) / 2 : null;
  const spreadBps = bestBid !== null && bestAsk !== null && midPrice !== null && midPrice > 0 ? ((bestAsk - bestBid) / midPrice) * 10_000 : null;
  const crossedBook = bestBid !== null && bestAsk !== null ? bestBid >= bestAsk : false;
  const lastEventMs = state.lastEventAt === null ? null : Date.parse(state.lastEventAt);
  const staleMs = lastEventMs === null || Number.isNaN(lastEventMs) ? 0 : Math.max(0, nowMs - lastEventMs);
  const stale = state.lastEventAt !== null && staleMs > freshnessBudgetMs;
  const reasonCodes: string[] = [];
  const notes: string[] = [];

  if (state.bids.size === 0) reasonCodes.push("missing_bids");
  if (state.asks.size === 0) reasonCodes.push("missing_asks");
  if (state.bids.size === 0 || state.asks.size === 0) reasonCodes.push("empty_book_side");
  if (state.lastInvalidLevel) reasonCodes.push("invalid_level");
  if (crossedBook) reasonCodes.push("crossed_book");
  if (state.lastSequenceGap) reasonCodes.push("sequence_gap");
  if (stale) reasonCodes.push("stale_book");
  if (state.exchange === "hyperliquid") notes.push("Hyperliquid l2Book replay is snapshot-like and has weaker gap detection than Binance sequence deltas.");
  if (state.checksum === null) notes.push("Checksum validation is not available for this Phase 6.2 book path.");

  let status: OrderBookQualitySnapshot["status"] = "healthy";
  if (state.lastEventAt === null) {
    status = "unavailable";
  } else if (stale) {
    status = "stale";
  } else if (state.lastSequenceGap) {
    status = "recovering";
  } else if (state.bids.size === 0 || state.asks.size === 0 || crossedBook || state.checksumValid === false || state.lastInvalidLevel) {
    status = "degraded";
  }

  return {
    exchange: state.exchange,
    marketType: state.marketType,
    symbol: state.symbol,
    timestamp,
    status,
    bestBid,
    bestAsk,
    midPrice,
    spreadBps,
    bidLevels: state.bids.size,
    askLevels: state.asks.size,
    sequence: state.sequence,
    previousSequence: state.previousSequence,
    checksum: state.checksum,
    checksumValid: state.checksumValid,
    sequenceGap: state.lastSequenceGap,
    crossedBook,
    staleMs,
    lastEventAt: state.lastEventAt,
    lastRestSnapshotAt: state.lastRestSnapshotAt,
    lastRecoveryAt: state.lastRecoveryAt,
    recoveryCount: state.recoveryCount,
    droppedEventCount: state.droppedEventCount,
    reasonCodes,
    notes
  };
}

function firstPrice(side: Map<number, number>) {
  const first = side.keys().next();
  return first.done ? null : first.value;
}

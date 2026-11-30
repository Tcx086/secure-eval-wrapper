import type { NormalizedBookEvent, OrderBookQualitySnapshot } from "@oml/shared";
import { finiteNumber, optionalSequence, positiveNumber } from "./normalizer-validation";
import { normalizeVenueSymbol } from "./subscription-planner";

type RecordLike = Record<string, unknown>;

export const DEFAULT_BINANCE_BOOTSTRAP_DEPTH = 1000;
export const DEFAULT_BINANCE_MAX_BUFFERED_DELTAS = 200;

export interface BinanceRestDepthSnapshotOptions {
  symbol: string;
  receivedAt?: string;
  rawChannel?: string;
  isRecovery?: boolean;
}

export interface BinanceBufferedAlignmentResult {
  appliedDeltas: number;
  droppedDeltas: number;
  alignmentFailed: boolean;
  latestQuality: OrderBookQualitySnapshot | null;
}

export interface BinanceBootstrapBookState {
  symbol: string;
  venueSymbol: string;
  restEndpoint: string;
  snapshotApplied: boolean;
  aligned: boolean;
  lastUpdateId: string | number | null;
  bufferedDeltas: NormalizedBookEvent[];
  droppedDeltas: number;
  appliedBufferedDeltas: number;
  alignmentFailures: number;
  maxBufferedDeltas: number;
}

export type ApplyBootstrapBookEvent = (event: NormalizedBookEvent) => OrderBookQualitySnapshot;

export function normalizeBinanceRestDepthSnapshot(payload: unknown, options: BinanceRestDepthSnapshotOptions): NormalizedBookEvent {
  const data = asRecord(payload, "REST depth snapshot");
  const receivedAt = options.receivedAt ?? new Date().toISOString();
  const normalized = normalizeVenueSymbol("binance", options.symbol);

  return {
    exchange: "binance",
    marketType: "perp",
    symbol: normalized.symbol,
    venueSymbol: normalized.venueSymbol,
    source: "rest",
    eventType: "snapshot",
    timestamp: receivedAt,
    receivedAt,
    bids: parseRestLevels(data.bids, "Binance REST bid level"),
    asks: parseRestLevels(data.asks, "Binance REST ask level"),
    firstSequence: null,
    sequence: optionalSequence(data.lastUpdateId),
    previousSequence: null,
    checksum: null,
    rawChannel: options.rawChannel ?? "fapi/v1/depth",
    isBootstrap: true,
    isRecovery: options.isRecovery ?? false
  };
}

export function createBinanceBootstrapBookState(input: {
  symbol: string;
  venueSymbol: string;
  restEndpoint: string;
  maxBufferedDeltas?: number;
}): BinanceBootstrapBookState {
  return {
    symbol: input.symbol,
    venueSymbol: input.venueSymbol,
    restEndpoint: input.restEndpoint,
    snapshotApplied: false,
    aligned: false,
    lastUpdateId: null,
    bufferedDeltas: [],
    droppedDeltas: 0,
    appliedBufferedDeltas: 0,
    alignmentFailures: 0,
    maxBufferedDeltas: input.maxBufferedDeltas ?? DEFAULT_BINANCE_MAX_BUFFERED_DELTAS
  };
}

export function bufferBinanceDepthDelta(state: BinanceBootstrapBookState, event: NormalizedBookEvent): number {
  state.bufferedDeltas.push(event);
  const overflow = Math.max(0, state.bufferedDeltas.length - state.maxBufferedDeltas);
  if (overflow > 0) {
    state.bufferedDeltas.splice(0, overflow);
    state.droppedDeltas += overflow;
  }
  return overflow;
}

export function applyBinanceRestSnapshotAndBufferedDeltas(
  state: BinanceBootstrapBookState,
  snapshot: NormalizedBookEvent,
  apply: ApplyBootstrapBookEvent
): BinanceBufferedAlignmentResult {
  state.snapshotApplied = true;
  state.lastUpdateId = snapshot.sequence;
  const snapshotQuality = apply(snapshot);
  const result = alignBufferedDeltas(state, apply);

  return {
    ...result,
    latestQuality: result.latestQuality ?? snapshotQuality
  };
}

export function applyOrBufferBinanceDepthDelta(
  state: BinanceBootstrapBookState,
  event: NormalizedBookEvent,
  apply: ApplyBootstrapBookEvent
): BinanceBufferedAlignmentResult {
  if (!state.snapshotApplied || !state.aligned) {
    bufferBinanceDepthDelta(state, event);
    if (state.snapshotApplied) {
      return alignBufferedDeltas(state, apply);
    }
    return { appliedDeltas: 0, droppedDeltas: 0, alignmentFailed: false, latestQuality: null };
  }

  return {
    appliedDeltas: 1,
    droppedDeltas: 0,
    alignmentFailed: false,
    latestQuality: apply(event)
  };
}

function alignBufferedDeltas(state: BinanceBootstrapBookState, apply: ApplyBootstrapBookEvent): BinanceBufferedAlignmentResult {
  const lastUpdateId = sequenceNumber(state.lastUpdateId);
  if (lastUpdateId === null) {
    state.alignmentFailures += 1;
    return { appliedDeltas: 0, droppedDeltas: 0, alignmentFailed: true, latestQuality: null };
  }

  let droppedDeltas = 0;
  while (state.bufferedDeltas.length > 0) {
    const first = state.bufferedDeltas[0];
    const sequence = sequenceNumber(first.sequence);
    if (sequence !== null && sequence <= lastUpdateId) {
      state.bufferedDeltas.shift();
      state.droppedDeltas += 1;
      droppedDeltas += 1;
      continue;
    }
    break;
  }

  const firstAlignedIndex = state.bufferedDeltas.findIndex((event) => deltaCoversSnapshotBoundary(event, lastUpdateId));
  if (firstAlignedIndex < 0) {
    return { appliedDeltas: 0, droppedDeltas, alignmentFailed: false, latestQuality: null };
  }

  if (firstAlignedIndex > 0) {
    state.bufferedDeltas.splice(0, firstAlignedIndex);
    state.droppedDeltas += firstAlignedIndex;
    droppedDeltas += firstAlignedIndex;
  }

  let latestQuality: OrderBookQualitySnapshot | null = null;
  let appliedDeltas = 0;
  const deltasToApply = state.bufferedDeltas.splice(0);

  for (const delta of deltasToApply) {
    const alignedDelta = appliedDeltas === 0 ? { ...delta, previousSequence: state.lastUpdateId } : delta;
    latestQuality = apply(alignedDelta);
    appliedDeltas += 1;
  }

  state.aligned = true;
  state.appliedBufferedDeltas += appliedDeltas;

  return { appliedDeltas, droppedDeltas, alignmentFailed: false, latestQuality };
}

function deltaCoversSnapshotBoundary(event: NormalizedBookEvent, lastUpdateId: number) {
  const first = sequenceNumber(event.firstSequence);
  const sequence = sequenceNumber(event.sequence);
  if (first === null || sequence === null) return false;
  const expectedNext = lastUpdateId + 1;
  return first <= expectedNext && sequence >= expectedNext;
}

function sequenceNumber(value: string | number | null): number | null {
  if (value === null) return null;
  const parsed = Number(value);
  return Number.isFinite(parsed) ? parsed : null;
}

function asRecord(value: unknown, context: string): RecordLike {
  if (typeof value !== "object" || value === null || Array.isArray(value)) {
    throw new Error(`Invalid Binance ${context} payload`);
  }
  return value as RecordLike;
}

function parseRestLevels(value: unknown, context: string) {
  if (!Array.isArray(value)) return [];

  return value
    .map((row) => {
      if (!Array.isArray(row) || row.length < 2) return null;
      try {
        const price = positiveNumber(row[0], `${context} price`);
        const size = finiteNumber(row[1], `${context} size`);
        if (size < 0) return null;
        return { price, size };
      } catch {
        return null;
      }
    })
    .filter((row): row is { price: number; size: number } => row !== null);
}

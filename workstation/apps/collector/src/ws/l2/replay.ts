import { createHash } from "node:crypto";
import { normalizeBinanceDepth, normalizeBinanceSnapshot, normalizeBybitBook, normalizeOkxBook } from "./normalizers";
import { BinanceL2Reconstructor, BybitL2Reconstructor, OkxL2Reconstructor } from "./reconstructors";
import { L2Error, type ApplyResult, type L2ReasonCode, type L2Venue, type TrustState, type TrustedBookView } from "./types";

export interface ReplayHeader {
  kind: "header";
  schemaVersion: 1;
  format: "exact-l2-raw-v1";
}

export interface ReplayFrame {
  kind: "frame";
  venue: L2Venue;
  source?: "websocket" | "rest";
  cycleId: string;
  localFrameOrdinal: string;
  receivedTime: string;
  availableTime: string;
  rawJsonPayload: string;
}

export interface ReplayControl {
  kind: "control";
  venue: L2Venue;
  cycleId: string;
  control: "connect" | "disconnect" | "reconnect" | "bootstrap_start" | "bootstrap_complete";
}

export type RawReplayRecord = ReplayHeader | ReplayFrame | ReplayControl;

export interface ReplayDecision {
  recordIndex: number;
  accepted: boolean;
  reason: L2ReasonCode | null;
  trustBefore: TrustState;
  trustAfter: TrustState;
}

export interface ExactReplayResult {
  decisions: ReplayDecision[];
  trustTransitions: string[];
  views: Partial<Record<L2Venue, TrustedBookView | null>>;
  venueHashes: Partial<Record<L2Venue, string>>;
  finalHash: string;
}

export function parseRawTranscript(text: string, maxRecords = 10_001): RawReplayRecord[] {
  const lines = text.split(/\r?\n/).filter((line) => line.trim().length > 0);
  if (lines.length > maxRecords) throw new L2Error("PROTOCOL_VIOLATION", "Replay record bound exceeded");
  try {
    return lines.map((line) => JSON.parse(line) as RawReplayRecord);
  } catch {
    throw new L2Error("PROTOCOL_VIOLATION", "Invalid replay JSONL");
  }
}

export function replayExactTranscript(records: readonly RawReplayRecord[], maxFrames = 10_000): ExactReplayResult {
  if (records[0]?.kind !== "header" || records[0].schemaVersion !== 1 || records[0].format !== "exact-l2-raw-v1") {
    throw new L2Error("PROTOCOL_VIOLATION", "Replay header missing");
  }
  const binance = new BinanceL2Reconstructor();
  const okx = new OkxL2Reconstructor();
  const bybit = new BybitL2Reconstructor();
  const decisions: ReplayDecision[] = [];
  const trustTransitions: string[] = [];
  let frames = 0;

  records.forEach((record, recordIndex) => {
    if (record.kind === "header") return;
    if (record.kind === "frame" && ++frames > maxFrames) throw new L2Error("PROTOCOL_VIOLATION", "Replay frame bound exceeded");
    let result: ApplyResult;
    const book = record.venue === "binance" ? binance.book : record.venue === "okx" ? okx.book : bybit.book;
    const transitionStart = book.trustTransitions.length;
    try {
      result = processRecord(record, binance, okx, bybit);
    } catch (error) {
      const reason = error instanceof L2Error ? error.code : "PROTOCOL_VIOLATION";
      result = book.invalidate(reason);
    }
    decisions.push({ recordIndex, ...result });
    trustTransitions.push(...book.trustTransitions.slice(transitionStart).map((transition) => `${record.venue}:${transition}`));
  });

  const views = { binance: binance.book.view(), okx: okx.book.view(), bybit: bybit.book.view() };
  const venueHashes = { binance: binance.book.stateHash(), okx: okx.book.stateHash(), bybit: bybit.book.stateHash() };
  const finalHash = createHash("sha256").update(JSON.stringify(venueHashes)).digest("hex");
  return { decisions, trustTransitions, views, venueHashes, finalHash };
}

function processRecord(
  record: ReplayFrame | ReplayControl,
  binance: BinanceL2Reconstructor,
  okx: OkxL2Reconstructor,
  bybit: BybitL2Reconstructor
): ApplyResult {
  if (record.kind === "control") {
    if (record.control === "bootstrap_start" && record.venue === "binance") {
      const before = binance.book.trust;
      binance.startBootstrap(record.cycleId);
      return { accepted: true, reason: null, trustBefore: before, trustAfter: binance.book.trust };
    }
    if (record.control === "disconnect" || record.control === "reconnect") {
      return record.venue === "binance" ? binance.disconnect() : record.venue === "okx" ? okx.disconnect() : bybit.disconnect();
    }
    const trust = record.venue === "binance" ? binance.book.trust : record.venue === "okx" ? okx.book.trust : bybit.book.trust;
    return { accepted: true, reason: null, trustBefore: trust, trustAfter: trust };
  }

  const options = {
    cycleId: record.cycleId,
    receivedTime: record.receivedTime,
    availableTime: record.availableTime,
    localFrameOrdinal: record.localFrameOrdinal
  };
  if (record.venue === "binance") {
    if (record.source === "rest") {
      const before = binance.book.trust;
      const result = binance.bootstrap(normalizeBinanceSnapshot(record.rawJsonPayload, options));
      return { accepted: result.accepted, reason: result.reason, trustBefore: before, trustAfter: binance.book.trust };
    }
    return binance.pushDelta(normalizeBinanceDepth(record.rawJsonPayload, options));
  }
  return record.venue === "okx"
    ? okx.apply(normalizeOkxBook(record.rawJsonPayload, options))
    : bybit.apply(normalizeBybitBook(record.rawJsonPayload, options));
}

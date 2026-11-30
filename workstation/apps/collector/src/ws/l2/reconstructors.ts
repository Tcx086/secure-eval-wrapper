import { ExactL2Book } from "./book-engine";
import { parseInteger } from "./decimal";
import type { ApplyResult, ExactBookFact } from "./types";

export interface BinanceBootstrapResult {
  accepted: boolean;
  reason: ApplyResult["reason"];
  discardedObsolete: number;
  appliedBuffered: number;
}

export class BinanceL2Reconstructor {
  readonly book = new ExactL2Book();
  private buffered: ExactBookFact[] = [];
  private overflowed = false;
  private bootstrapCycle: string | null = null;

  constructor(private readonly maxBufferedDeltas = 10_000) {}

  startBootstrap(cycleId: string): void {
    if (this.book.trust === "LIVE") this.book.disconnect();
    this.book.beginResync();
    this.bootstrapCycle = cycleId;
    this.buffered = [];
    this.overflowed = false;
  }

  pushDelta(fact: ExactBookFact): ApplyResult {
    if (this.book.trust === "LIVE") return this.book.apply(fact);
    if (this.bootstrapCycle === null) this.bootstrapCycle = fact.cycleId;
    if (fact.cycleId !== this.bootstrapCycle) return this.book.invalidate("CYCLE_MISMATCH");
    if (this.buffered.length >= this.maxBufferedDeltas) {
      this.overflowed = true;
      return this.book.invalidate("BOOTSTRAP_BUFFER_OVERFLOW");
    }
    this.buffered.push(fact);
    return { accepted: true, reason: null, trustBefore: this.book.trust, trustAfter: this.book.trust };
  }

  bootstrap(snapshot: ExactBookFact): BinanceBootstrapResult {
    if (this.overflowed) {
      this.book.invalidate("BOOTSTRAP_BUFFER_OVERFLOW");
      return { accepted: false, reason: "BOOTSTRAP_BUFFER_OVERFLOW", discardedObsolete: 0, appliedBuffered: 0 };
    }
    if (this.bootstrapCycle !== null && snapshot.cycleId !== this.bootstrapCycle) {
      this.book.invalidate("CYCLE_MISMATCH");
      return { accepted: false, reason: "CYCLE_MISMATCH", discardedObsolete: 0, appliedBuffered: 0 };
    }
    if (snapshot.integrity.venue !== "binance" || snapshot.integrity.kind !== "snapshot") {
      this.book.invalidate("PROTOCOL_VIOLATION");
      return { accepted: false, reason: "PROTOCOL_VIOLATION", discardedObsolete: 0, appliedBuffered: 0 };
    }
    const lastUpdateId = parseInteger(snapshot.integrity.lastUpdateId);
    let discardedObsolete = 0;
    while (this.buffered.length > 0 && finalUpdate(this.buffered[0]) < lastUpdateId) {
      this.buffered.shift();
      discardedObsolete += 1;
    }
    const firstIndex = this.buffered.findIndex((fact) => firstUpdate(fact) <= lastUpdateId && finalUpdate(fact) >= lastUpdateId);
    if (firstIndex < 0) {
      this.book.invalidate("BOOTSTRAP_ALIGNMENT_FAILED");
      return { accepted: false, reason: "BOOTSTRAP_ALIGNMENT_FAILED", discardedObsolete, appliedBuffered: 0 };
    }
    discardedObsolete += firstIndex;
    this.buffered.splice(0, firstIndex);
    const snapshotResult = this.book.apply(snapshot);
    if (!snapshotResult.accepted) return { accepted: false, reason: snapshotResult.reason, discardedObsolete, appliedBuffered: 0 };
    let appliedBuffered = 0;
    const first = this.buffered.shift()!;
    let result = this.book.apply(first, { binanceBootstrapBoundary: snapshot.integrity.lastUpdateId });
    if (result.accepted) appliedBuffered += 1;
    while (result.accepted && this.buffered.length > 0) {
      result = this.book.apply(this.buffered.shift()!);
      if (result.accepted) appliedBuffered += 1;
    }
    if (!result.accepted) return { accepted: false, reason: result.reason, discardedObsolete, appliedBuffered };
    this.bootstrapCycle = snapshot.cycleId;
    return { accepted: true, reason: null, discardedObsolete, appliedBuffered };
  }

  disconnect(): ApplyResult {
    this.bootstrapCycle = null;
    this.buffered = [];
    this.overflowed = false;
    return this.book.disconnect();
  }
}

export class OkxL2Reconstructor {
  readonly book = new ExactL2Book();
  apply(fact: ExactBookFact): ApplyResult { return this.book.apply(fact); }
  disconnect(): ApplyResult { return this.book.disconnect(); }
}

export class BybitL2Reconstructor {
  readonly book = new ExactL2Book();
  apply(fact: ExactBookFact): ApplyResult { return this.book.apply(fact); }
  disconnect(): ApplyResult { return this.book.disconnect(); }
}

function firstUpdate(fact: ExactBookFact): bigint {
  if (fact.integrity.venue !== "binance" || fact.integrity.kind !== "delta") return 1n;
  return parseInteger(fact.integrity.firstUpdateId);
}

function finalUpdate(fact: ExactBookFact): bigint {
  if (fact.integrity.venue !== "binance" || fact.integrity.kind !== "delta") return -1n;
  return parseInteger(fact.integrity.finalUpdateId);
}

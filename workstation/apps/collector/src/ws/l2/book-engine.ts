import { createHash } from "node:crypto";
import { ExactBookSide, type BookSideProfile } from "./book-side";
import { compareExact, parseInteger } from "./decimal";
import { prepareAndValidateFact, type PreparedExactBookFact } from "./prepared-frame";
import {
  L2Error,
  type ApplyResult,
  type ExactBookFact,
  type L2ReasonCode,
  type TrustState,
  type TrustedBookView,
  type TrustedTopNBookView,
  type VenueIntegrity
} from "./types";

export interface ApplyOptions {
  binanceBootstrapBoundary?: string;
  profile?: ApplyProfile;
}

export interface ApplyProfile extends BookSideProfile {
  prevalidationNs: bigint;
  bookValidationNs: bigint;
  metadataCommitNs: bigint;
}

export class ExactL2Book {
  private bids = new ExactBookSide();
  private asks = new ExactBookSide();
  private trustState: TrustState = "AWAITING_SNAPSHOT";
  private cycleId: string | null = null;
  private identity: Pick<ExactBookFact, "venue" | "market" | "symbol" | "venueSymbol"> | null = null;
  private integrity: VenueIntegrity | null = null;
  private receivedTime: string | null = null;
  private availableTime: string | null = null;
  readonly trustTransitions: string[] = [];

  get trust(): TrustState {
    return this.trustState;
  }

  apply(fact: ExactBookFact, options: ApplyOptions = {}): ApplyResult {
    const before = this.trustState;
    try {
      const started = options.profile && fact.eventType === "delta" ? process.hrtime.bigint() : 0n;
      const prepared = prepareAndValidateFact(fact);
      if (options.profile && fact.eventType === "delta") options.profile.decimalParseNs += process.hrtime.bigint() - started;
      if (fact.eventType === "snapshot" && this.trustState === "UNTRUSTED") this.setTrust("RESYNCING");
      if (fact.eventType === "snapshot") this.applySnapshot(prepared);
      else this.applyDelta(prepared, options);
      return { accepted: true, reason: null, trustBefore: before, trustAfter: this.trustState };
    } catch (error) {
      const reason = error instanceof L2Error ? error.code : "PROTOCOL_VIOLATION";
      if (!(reason === "SNAPSHOT_REQUIRED" && this.trustState === "AWAITING_SNAPSHOT")) this.setTrust("UNTRUSTED");
      return { accepted: false, reason, trustBefore: before, trustAfter: this.trustState };
    }
  }

  disconnect(): ApplyResult {
    const before = this.trustState;
    if (before === "LIVE") this.setTrust("UNTRUSTED");
    return { accepted: true, reason: null, trustBefore: before, trustAfter: this.trustState };
  }

  beginResync(): ApplyResult {
    const before = this.trustState;
    if (before === "UNTRUSTED") this.setTrust("RESYNCING");
    return { accepted: true, reason: null, trustBefore: before, trustAfter: this.trustState };
  }

  invalidate(reason: L2ReasonCode): ApplyResult {
    const before = this.trustState;
    this.setTrust("UNTRUSTED");
    return { accepted: false, reason, trustBefore: before, trustAfter: this.trustState };
  }

  view(): TrustedBookView | null {
    if (this.trustState !== "LIVE" || !this.identity || !this.cycleId || !this.integrity || !this.receivedTime || !this.availableTime) return null;
    const bids = this.bids.ordered(true);
    const asks = this.asks.ordered(false);
    return {
      ...this.identity,
      cycleId: this.cycleId,
      latestNativeIntegrity: { ...this.integrity },
      latestReceivedTime: this.receivedTime,
      latestAvailableTime: this.availableTime,
      bestBid: bids[0],
      bestAsk: asks[0],
      bids,
      asks,
      bidDepth: bids.length,
      askDepth: asks.length
    };
  }

  topNView(n: number): TrustedTopNBookView | null {
    if (!Number.isSafeInteger(n) || n < 0) throw new RangeError("n must be a non-negative safe integer");
    if (this.trustState !== "LIVE" || !this.identity || !this.cycleId || !this.integrity || !this.receivedTime || !this.availableTime) return null;
    const bids = this.bids.topN(true, n), asks = this.asks.topN(false, n);
    return {
      ...this.identity,
      cycleId: this.cycleId,
      latestNativeIntegrity: { ...this.integrity },
      latestReceivedTime: this.receivedTime,
      latestAvailableTime: this.availableTime,
      bestBid: bids[0] ?? this.bids.best(true)!,
      bestAsk: asks[0] ?? this.asks.best(false)!,
      bids,
      asks,
      bidDepth: this.bids.size,
      askDepth: this.asks.size,
      requestedDepth: n
    };
  }

  stateHash(): string {
    return createHash("sha256").update(JSON.stringify({ trust: this.trustState, view: this.rawState() })).digest("hex");
  }

  contentHash(): string {
    return createHash("sha256").update(JSON.stringify(this.rawState())).digest("hex");
  }

  private rawState() {
    return {
      identity: this.identity,
      cycleId: this.cycleId,
      integrity: this.integrity,
      receivedTime: this.receivedTime,
      availableTime: this.availableTime,
      bids: this.bids.ordered(true),
      asks: this.asks.ordered(false)
    };
  }

  private applySnapshot(prepared: PreparedExactBookFact): void {
    const fact = prepared.originalFact;
    validateSnapshotIntegrity(fact);
    const bids = new ExactBookSide();
    const asks = new ExactBookSide();
    for (const level of prepared.bids) bids.applyPrepared(level, true);
    for (const level of prepared.asks) asks.applyPrepared(level, true);
    validateBook(bids, asks);
    this.bids = bids;
    this.asks = asks;
    this.commitMetadata(fact);
    this.setTrust("LIVE");
  }

  private applyDelta(prepared: PreparedExactBookFact, options: ApplyOptions): void {
    const fact = prepared.originalFact;
    let started = options.profile ? process.hrtime.bigint() : 0n;
    if (this.trustState !== "LIVE") throw new L2Error("SNAPSHOT_REQUIRED");
    if (this.cycleId !== fact.cycleId) throw new L2Error("CYCLE_MISMATCH");
    if (!this.identity || fact.venue !== this.identity.venue || fact.symbol !== this.identity.symbol || fact.venueSymbol !== this.identity.venueSymbol) {
      throw new L2Error("PROTOCOL_VIOLATION", "Book identity changed");
    }
    validateDeltaIntegrity(fact, this.integrity, options);
    if (options.profile) options.profile.prevalidationNs += process.hrtime.bigint() - started;
    started = options.profile ? process.hrtime.bigint() : 0n;
    const bids = this.bids.beginJournal(options.profile);
    const asks = this.asks.beginJournal(options.profile);
    if (options.profile) options.profile.journalCreationNs += process.hrtime.bigint() - started;
    try {
      for (const level of prepared.bids) bids.applyPrepared(level);
      for (const level of prepared.asks) asks.applyPrepared(level);
      started = options.profile ? process.hrtime.bigint() : 0n;
      validateBook(this.bids, this.asks);
      if (options.profile) options.profile.bookValidationNs += process.hrtime.bigint() - started;
      started = options.profile ? process.hrtime.bigint() : 0n;
      bids.commit();
      asks.commit();
      if (options.profile) options.profile.journalCreationNs += process.hrtime.bigint() - started;
    } catch (error) {
      asks.rollback();
      bids.rollback();
      throw error;
    }
    started = options.profile ? process.hrtime.bigint() : 0n;
    this.commitMetadata(fact);
    if (options.profile) options.profile.metadataCommitNs += process.hrtime.bigint() - started;
  }

  private commitMetadata(fact: ExactBookFact): void {
    this.identity = { venue: fact.venue, market: fact.market, symbol: fact.symbol, venueSymbol: fact.venueSymbol };
    this.cycleId = fact.cycleId;
    this.integrity = { ...fact.integrity };
    this.receivedTime = fact.receivedTime;
    this.availableTime = fact.availableTime;
  }

  private setTrust(next: TrustState): void {
    if (next === this.trustState) return;
    this.trustTransitions.push(`${this.trustState}->${next}`);
    this.trustState = next;
  }
}

function validateBook(bids: ExactBookSide, asks: ExactBookSide): void {
  const bestBid = bids.bestExactPrice(true);
  const bestAsk = asks.bestExactPrice(false);
  if (!bestBid || !bestAsk) throw new L2Error("EMPTY_BOOK_SIDE");
  if (compareExact(bestBid, bestAsk) >= 0) throw new L2Error("CROSSED_BOOK");
}


function validateSnapshotIntegrity(fact: ExactBookFact): void {
  if (fact.venue === "binance") {
    if (fact.source !== "rest" || fact.integrity.venue !== "binance" || fact.integrity.kind !== "snapshot") throw new L2Error("PROTOCOL_VIOLATION");
    parseInteger(fact.integrity.lastUpdateId);
  } else if (fact.venue === "okx") {
    if (fact.integrity.venue !== "okx" || parseInteger(fact.integrity.prevSeqId) !== -1n) throw new L2Error("PROTOCOL_VIOLATION");
    parseInteger(fact.integrity.seqId);
  } else {
    if (fact.integrity.venue !== "bybit") throw new L2Error("PROTOCOL_VIOLATION");
    parseInteger(fact.integrity.updateId);
    parseInteger(fact.integrity.crossSequence);
  }
}

function validateDeltaIntegrity(fact: ExactBookFact, previous: VenueIntegrity | null, options: ApplyOptions): void {
  if (!previous) throw new L2Error("SNAPSHOT_REQUIRED");
  if (fact.venue === "binance") {
    if (fact.integrity.venue !== "binance" || fact.integrity.kind !== "delta") throw new L2Error("PROTOCOL_VIOLATION");
    const first = parseInteger(fact.integrity.firstUpdateId);
    const final = parseInteger(fact.integrity.finalUpdateId);
    const boundary = options.binanceBootstrapBoundary;
    if (boundary !== undefined) {
      const snapshotId = parseInteger(boundary);
      if (first > snapshotId || final < snapshotId) throw new L2Error("BOOTSTRAP_ALIGNMENT_FAILED");
    } else {
      const previousFinal = previous.venue === "binance" && previous.kind === "delta" ? previous.finalUpdateId : null;
      if (previousFinal === null || fact.integrity.previousFinalUpdateId !== previousFinal) throw new L2Error("SEQUENCE_MISMATCH");
    }
  } else if (fact.venue === "okx") {
    if (fact.integrity.venue !== "okx" || previous.venue !== "okx" || fact.integrity.prevSeqId !== previous.seqId) {
      throw new L2Error("SEQUENCE_MISMATCH");
    }
    parseInteger(fact.integrity.seqId);
  } else {
    if (fact.integrity.venue !== "bybit" || previous.venue !== "bybit") throw new L2Error("SEQUENCE_MISMATCH");
    const update = parseInteger(fact.integrity.updateId);
    const sequence = parseInteger(fact.integrity.crossSequence);
    if (update === 1n) throw new L2Error("PROTOCOL_VIOLATION", "Bybit u=1 must be a snapshot");
    if (update <= parseInteger(previous.updateId) || sequence < parseInteger(previous.crossSequence)) throw new L2Error("SEQUENCE_MISMATCH");
  }
}

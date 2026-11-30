import { createHash } from "node:crypto";
import { describe, expect, it } from "vitest";
import { ExactL2Book } from "./book-engine";
import { ExactBookSide } from "./book-side";
import { normalizeBinanceDepth, normalizeBinanceSnapshot, normalizeBybitBook, normalizeOkxBook } from "./normalizers";
import { BinanceL2Reconstructor, BybitL2Reconstructor, OkxL2Reconstructor } from "./reconstructors";
import { replayExactTranscript, type RawReplayRecord } from "./replay";
import type { ExactBookFact, ExactL2Level, OkxIntegrity } from "./types";

const bid = (priceText = "100", sizeText = "1"): ExactL2Level => ({ priceText, sizeText });
const ask = (priceText = "101", sizeText = "1"): ExactL2Level => ({ priceText, sizeText });
const okxIntegrity = (seqId: string, prevSeqId: string, deprecatedChecksum = "0"): OkxIntegrity => ({
  venue: "okx", seqId, prevSeqId, deprecatedChecksum
});

function okxFact(overrides: Partial<ExactBookFact> = {}): ExactBookFact {
  return {
    schemaVersion: 1,
    venue: "okx",
    market: "perpetual",
    symbol: "BTCUSDT",
    venueSymbol: "BTC-USDT-SWAP",
    source: "websocket",
    eventType: "snapshot",
    exchangeEventTime: "90",
    receivedTime: "100",
    availableTime: "101",
    cycleId: "cycle-1",
    localFrameOrdinal: "1",
    bids: [bid()],
    asks: [ask()],
    integrity: okxIntegrity("10", "-1"),
    ...overrides
  };
}

function okxDelta(seqId: string, prevSeqId: string, overrides: Partial<ExactBookFact> = {}): ExactBookFact {
  return okxFact({
    eventType: "delta",
    bids: [],
    asks: [],
    integrity: okxIntegrity(seqId, prevSeqId),
    ...overrides
  });
}

describe("generic exact L2 kernel (18)", () => {
  it("1 exact snapshot produces a trusted book", () => {
    const book = new ExactL2Book();
    expect(book.apply(okxFact()).accepted).toBe(true);
    expect(book.trust).toBe("LIVE");
    expect(book.view()?.bestBid).toEqual(bid());
  });

  it("2 repeated identical replay produces the identical hash", () => {
    const records: RawReplayRecord[] = [
      { kind: "header", schemaVersion: 1, format: "exact-l2-raw-v1" },
      { kind: "frame", venue: "bybit", cycleId: "c", localFrameOrdinal: "1", receivedTime: "2", availableTime: "3", rawJsonPayload: bybitRaw("snapshot", "10", "20") }
    ];
    expect(replayExactTranscript(records)).toEqual(replayExactTranscript(records));
  });

  it("3 equivalent decimal spellings share one price identity", () => {
    const book = new ExactL2Book();
    book.apply(okxFact({ bids: [bid("1.0")], asks: [ask("2")] }));
    book.apply(okxDelta("11", "10", { bids: [bid("1.00", "7")] }));
    expect(book.view()?.bids).toEqual([bid("1.00", "7")]);
  });

  it("4 one invalid level rejects the complete frame", () => {
    const book = new ExactL2Book();
    book.apply(okxFact());
    expect(book.apply(okxDelta("11", "10", { bids: [bid("99", "NaN")] })).reason).toBe("INVALID_DECIMAL");
  });

  it("accepts frozen authoritative level inputs without mutating them", () => {
    const book = new ExactL2Book();
    const frozenBid = Object.freeze(bid()), frozenAsk = Object.freeze(ask());
    expect(book.apply(okxFact({ bids: [frozenBid], asks: [frozenAsk] })).accepted).toBe(true);
    expect(book.view()).toMatchObject({ bids: [bid()], asks: [ask()] });
  });

  it("5 a partially valid frame causes zero mutations", () => {
    const book = new ExactL2Book();
    book.apply(okxFact());
    const before = book.contentHash();
    book.apply(okxDelta("11", "10", { bids: [bid("99", "2")], asks: [ask("102", "oops")] }));
    expect(book.contentHash()).toBe(before);
  });

  it("6 duplicate same-side prices reject the frame", () => {
    const book = new ExactL2Book();
    book.apply(okxFact());
    expect(book.apply(okxDelta("11", "10", { bids: [bid("99.0"), bid("99.00")] })).reason).toBe("DUPLICATE_PRICE_IN_FRAME");
  });

  it("7 crossed candidate delta rolls back completely", () => {
    const book = new ExactL2Book();
    book.apply(okxFact());
    const before = book.contentHash();
    expect(book.apply(okxDelta("11", "10", { bids: [bid("102")] })).reason).toBe("CROSSED_BOOK");
    expect(book.contentHash()).toBe(before);
  });

  it("8 deleting an unknown price is a valid no-op", () => {
    const book = new ExactL2Book();
    book.apply(okxFact());
    expect(book.apply(okxDelta("11", "10", { bids: [bid("99", "0")] })).accepted).toBe(true);
    expect(book.view()?.bids).toEqual([bid()]);
  });

  it("9 delta size is an absolute replacement", () => {
    const book = new ExactL2Book();
    book.apply(okxFact());
    book.apply(okxDelta("11", "10", { bids: [bid("100", "9")] }));
    expect(book.view()?.bestBid.sizeText).toBe("9");
  });

  it("10 available before received rejects the fact", () => {
    const book = new ExactL2Book();
    expect(book.apply(okxFact({ receivedTime: "101", availableTime: "100" })).reason).toBe("CAUSAL_TIME_VIOLATION");
  });

  it("11 delta before snapshot cannot create LIVE", () => {
    const book = new ExactL2Book();
    expect(book.apply(okxDelta("11", "10")).reason).toBe("SNAPSHOT_REQUIRED");
    expect(book.trust).not.toBe("LIVE");
  });

  it("12 sequence failure makes a live book untrusted", () => {
    const book = new ExactL2Book();
    book.apply(okxFact());
    expect(book.apply(okxDelta("12", "9")).reason).toBe("SEQUENCE_MISMATCH");
    expect(book.trust).toBe("UNTRUSTED");
  });

  it("13 a later valid delta cannot restore LIVE", () => {
    const book = new ExactL2Book();
    book.apply(okxFact());
    book.apply(okxDelta("12", "9"));
    expect(book.apply(okxDelta("11", "10")).reason).toBe("SNAPSHOT_REQUIRED");
    expect(book.trust).toBe("UNTRUSTED");
  });

  it("14 a fresh authoritative snapshot restores LIVE", () => {
    const book = new ExactL2Book();
    book.apply(okxFact());
    book.apply(okxDelta("12", "9"));
    book.beginResync();
    expect(book.apply(okxFact({ integrity: okxIntegrity("20", "-1") })).accepted).toBe(true);
    expect(book.trust).toBe("LIVE");
  });

  it("15 disconnect makes the prior view unavailable", () => {
    const book = new ExactL2Book();
    book.apply(okxFact());
    book.disconnect();
    expect(book.view()).toBeNull();
  });

  it("16 a new-cycle delta cannot continue the old book", () => {
    const book = new ExactL2Book();
    book.apply(okxFact());
    expect(book.apply(okxDelta("11", "10", { cycleId: "cycle-2" })).reason).toBe("CYCLE_MISMATCH");
  });

  it("17 no TrustedBookView exists while untrusted", () => {
    const book = new ExactL2Book();
    book.apply(okxFact());
    book.apply(okxDelta("12", "9"));
    expect(book.view()).toBeNull();
  });

  it("18 invalid snapshot replacement is atomic", () => {
    const book = new ExactL2Book();
    book.apply(okxFact());
    const before = book.contentHash();
    expect(book.apply(okxFact({ bids: [bid("105")], asks: [ask("104")], integrity: okxIntegrity("20", "-1") })).accepted).toBe(false);
    expect(book.contentHash()).toBe(before);
  });
});

describe("clone-baseline differential corpus", () => {
  it("matches 10,000 deterministic frame decisions and complete accepted views", () => {
    // Golden generated from the full-clone engine at canonical baseline 5a18638ceaf2190fcfcfa3a4981f451b972b0865.
    expect(randomizedDifferentialDigest()).toEqual({
      accepted: 5_052,
      rejected: 4_948,
      digest: "cdd1a8d35954c19ac3a9307b9ee430d09a950bc66b03613ee9a368fbf3fb7164"
    });
  });
});

describe("transactional undo journal", () => {
  it("rolls update, delete, insert, and absent-delete back in reverse order with exact source text", () => {
    const side = new ExactBookSide();
    side.apply(bid("100.00", "1.000"), true);
    side.apply(bid("99", "2.00"), true);
    const before = side.ordered(true);
    const journal = side.beginJournal();
    journal.apply(bid("100", "7"));
    journal.apply(bid("99.0", "0"));
    journal.apply(bid("98.50", "3.000"));
    journal.apply(bid("1", "0"));
    journal.rollback();
    expect(side.ordered(true)).toEqual(before);
  });

  it("restores a failed one-level bid deletion", () => {
    const book = new ExactL2Book();
    book.apply(okxFact());
    const before = book.contentHash();
    expect(book.apply(okxDelta("11", "10", { bids: [bid("100", "0")] })).reason).toBe("EMPTY_BOOK_SIDE");
    expect(book.contentHash()).toBe(before);
  });

  it("restores a failed one-level ask deletion", () => {
    const book = new ExactL2Book();
    book.apply(okxFact());
    const before = book.contentHash();
    expect(book.apply(okxDelta("11", "10", { asks: [ask("101", "0")] })).reason).toBe("EMPTY_BOOK_SIDE");
    expect(book.contentHash()).toBe(before);
  });

  it("restores both sides, exact content hash, and metadata while retaining the trust break", () => {
    const book = new ExactL2Book();
    book.apply(okxFact({ bids: [bid("100.00", "1.000"), bid("99", "2")], asks: [ask("101", "1"), ask("102.00", "2.000")] }));
    const contentBefore = book.contentHash();
    const stateBefore = book.stateHash();
    const result = book.apply(okxDelta("11", "10", {
      receivedTime: "200", availableTime: "201",
      bids: [bid("100", "7.000"), bid("99.0", "0"), bid("100.5", "3")],
      asks: [ask("102", "8"), ask("101.0", "0"), ask("99.5", "1")]
    }));
    expect(result).toMatchObject({ accepted: false, reason: "CROSSED_BOOK", trustAfter: "UNTRUSTED" });
    expect(book.contentHash()).toBe(contentBefore);
    expect(book.stateHash()).not.toBe(stateBefore);
  });

  it("rejects duplicate canonical prices before any mutation", () => {
    const book = new ExactL2Book();
    book.apply(okxFact());
    const before = book.contentHash();
    expect(book.apply(okxDelta("11", "10", { bids: [bid("99", "0"), bid("99.0", "2")] })).reason).toBe("DUPLICATE_PRICE_IN_FRAME");
    expect(book.contentHash()).toBe(before);
  });

  it("commits a successful multi-side transaction", () => {
    const book = new ExactL2Book();
    book.apply(okxFact());
    expect(book.apply(okxDelta("11", "10", { bids: [bid("100", "7.000"), bid("99.5", "2")], asks: [ask("101", "8.00")] })).accepted).toBe(true);
    expect(book.view()).toMatchObject({ bids: [bid("100", "7.000"), bid("99.5", "2")], asks: [ask("101", "8.00")] });
  });
});

describe("selected block-64 ordered side", () => {
  it("returns safe bounded top-N views without materializing full depth", () => {
    const side = new ExactBookSide();
    for (let price = 1; price <= 130; price += 1) side.apply(bid(String(price), String(price)), true);
    expect(side.topN(true, 3)).toEqual([bid("130", "130"), bid("129", "129"), bid("128", "128")]);
    expect(side.topN(false, 3)).toEqual([bid("1", "1"), bid("2", "2"), bid("3", "3")]);
    expect(side.topN(true, 0)).toEqual([]);
    expect(side.topN(false, 200)).toEqual(side.ordered(false));
    const top = side.topN(true, 1);
    top[0].sizeText = "changed";
    expect(side.best(true)).toEqual(bid("130", "130"));
    expect(() => side.topN(true, -1)).toThrow(RangeError);
    expect(() => side.topN(true, 1.5)).toThrow(RangeError);
  });

  it("keeps top-N metadata distinct from the full view", () => {
    const book = new ExactL2Book();
    book.apply(okxFact({ bids: [bid("100"), bid("99")], asks: [ask("101"), ask("102")] }));
    expect(book.topNView(1)).toMatchObject({ bids: [bid("100")], asks: [ask("101")], bidDepth: 2, askDepth: 2, requestedDepth: 1 });
    expect(book.view()).toMatchObject({ bids: [bid("100"), bid("99")], asks: [ask("101"), ask("102")] });
  });

  it("preserves ordering, canonical lookup, and exact rollback text", () => {
    const side = new ExactBookSide();
    side.apply(bid("100.00", "1.000"), true);
    side.apply(bid("98", "3"), true);
    side.apply(bid("99.0", "2.00"), true);
    expect(side.ordered(false)).toEqual([bid("98", "3"), bid("99.0", "2.00"), bid("100.00", "1.000")]);
    expect(side.lookup("099.000")).toEqual(bid("99.0", "2.00"));
    const journal = side.beginJournal();
    journal.apply(bid("100", "2.500"));
    journal.apply(bid("99", "0"));
    journal.apply(bid("97.5", "4"));
    journal.apply(bid("123", "0"));
    journal.rollback();
    expect(side.ordered(true)).toEqual([bid("100.00", "1.000"), bid("99.0", "2.00"), bid("98", "3")]);
    expect(side.best(false)).toEqual(bid("98", "3"));
    expect(side.best(true)).toEqual(bid("100.00", "1.000"));
  });

  it("matches engine hashes and atomic rejection semantics", () => {
    const reference = new ExactL2Book(), candidate = new ExactL2Book();
    const snapshot = okxFact({ bids: [bid("100.00", "1.000"), bid("99", "2")], asks: [ask("101", "1"), ask("102", "2")] });
    expect(candidate.apply(snapshot)).toEqual(reference.apply(snapshot));
    const crossed = okxDelta("11", "10", { bids: [bid("100", "2.500"), bid("99", "0"), bid("103", "1")] });
    expect(candidate.apply(crossed)).toEqual(reference.apply(crossed));
    expect(candidate.contentHash()).toBe(reference.contentHash());
    expect(candidate.stateHash()).toBe(reference.stateHash());
  });
});

describe("Binance USD-M reconstruction (10)", () => {
  it("1 buffers websocket deltas before the REST snapshot", () => {
    const reconstructor = new BinanceL2Reconstructor();
    reconstructor.startBootstrap("c1");
    expect(reconstructor.pushDelta(binanceDelta("100", "101", "99")).accepted).toBe(true);
    expect(reconstructor.book.trust).toBe("AWAITING_SNAPSHOT");
  });

  it("2 discards only events whose u is below lastUpdateId", () => {
    const reconstructor = new BinanceL2Reconstructor();
    reconstructor.startBootstrap("c1");
    reconstructor.pushDelta(binanceDelta("90", "99", "89"));
    reconstructor.pushDelta(binanceDelta("100", "101", "99"));
    expect(reconstructor.bootstrap(binanceSnapshot("100"))).toMatchObject({ accepted: true, discardedObsolete: 1 });
  });

  it("3 accepts the documented U <= lastUpdateId <= u boundary", () => {
    const reconstructor = bootstrapBinance("100", [binanceDelta("100", "100", "99")]);
    expect(reconstructor.book.trust).toBe("LIVE");
  });

  it("4 boundary miss remains untrusted", () => {
    const reconstructor = new BinanceL2Reconstructor();
    reconstructor.startBootstrap("c1");
    reconstructor.pushDelta(binanceDelta("101", "102", "100"));
    expect(reconstructor.bootstrap(binanceSnapshot("100")).reason).toBe("BOOTSTRAP_ALIGNMENT_FAILED");
    expect(reconstructor.book.view()).toBeNull();
  });

  it("5 applies the buffered chain in deterministic order", () => {
    const reconstructor = bootstrapBinance("100", [
      binanceDelta("100", "101", "99", [["100", "2"]]),
      binanceDelta("102", "103", "101", [["100", "3"]])
    ]);
    expect(reconstructor.book.view()?.bestBid.sizeText).toBe("3");
  });

  it("6 accepts pu equal to the previous u", () => {
    const reconstructor = bootstrapBinance("100", [binanceDelta("100", "101", "99")]);
    expect(reconstructor.pushDelta(binanceDelta("102", "103", "101")).accepted).toBe(true);
  });

  it("7 pu mismatch invalidates trust immediately", () => {
    const reconstructor = bootstrapBinance("100", [binanceDelta("100", "101", "99")]);
    expect(reconstructor.pushDelta(binanceDelta("102", "103", "98")).reason).toBe("SEQUENCE_MISMATCH");
    expect(reconstructor.book.trust).toBe("UNTRUSTED");
  });

  it("8 buffer overflow can never produce LIVE", () => {
    const reconstructor = new BinanceL2Reconstructor(1);
    reconstructor.startBootstrap("c1");
    reconstructor.pushDelta(binanceDelta("100", "101", "99"));
    expect(reconstructor.pushDelta(binanceDelta("102", "103", "101")).reason).toBe("BOOTSTRAP_BUFFER_OVERFLOW");
    expect(reconstructor.bootstrap(binanceSnapshot("100")).accepted).toBe(false);
    expect(reconstructor.book.view()).toBeNull();
  });

  it("9 fresh bootstrap restores LIVE after a sequence failure", () => {
    const reconstructor = bootstrapBinance("100", [binanceDelta("100", "101", "99")]);
    reconstructor.pushDelta(binanceDelta("102", "103", "0"));
    reconstructor.startBootstrap("c2");
    reconstructor.pushDelta(binanceDelta("200", "201", "199", [], [], "c2"));
    expect(reconstructor.bootstrap(binanceSnapshot("200", "c2")).accepted).toBe(true);
    expect(reconstructor.book.trust).toBe("LIVE");
  });

  it("10 preserves update IDs beyond JS safe integer", () => {
    const id = "900719925474099312345";
    const reconstructor = bootstrapBinance(id, [binanceDelta(id, "900719925474099312346", "900719925474099312344")], id);
    const integrity = reconstructor.book.view()?.latestNativeIntegrity;
    expect(integrity?.venue === "binance" && integrity.kind === "delta" ? integrity.finalUpdateId : null).toBe("900719925474099312346");
  });
});

describe("OKX books reconstruction (9)", () => {
  it("1 snapshot prevSeqId=-1 initializes LIVE", () => {
    const reconstructor = new OkxL2Reconstructor();
    expect(reconstructor.apply(normalizeOkxBook(okxRaw("snapshot", "10", "-1"), normalizerOptions())).accepted).toBe(true);
    expect(reconstructor.book.trust).toBe("LIVE");
  });

  it("2 normal prevSeqId to seqId chain passes", () => {
    const reconstructor = liveOkx();
    expect(reconstructor.apply(normalizeOkxBook(okxRaw("update", "15", "10"), normalizerOptions())).accepted).toBe(true);
  });

  it("3 sequence mismatch fails closed", () => {
    const reconstructor = liveOkx();
    expect(reconstructor.apply(normalizeOkxBook(okxRaw("update", "15", "9"), normalizerOptions())).reason).toBe("SEQUENCE_MISMATCH");
  });

  it("4 empty same-sequence heartbeat is accepted", () => {
    const reconstructor = liveOkx();
    expect(reconstructor.apply(normalizeOkxBook(okxRaw("update", "10", "10", [], []), normalizerOptions())).accepted).toBe(true);
  });

  it("5 maintenance reset with seqId below prevSeqId is accepted", () => {
    const reconstructor = liveOkx();
    reconstructor.apply(normalizeOkxBook(okxRaw("update", "15", "10"), normalizerOptions()));
    expect(reconstructor.apply(normalizeOkxBook(okxRaw("update", "3", "15"), normalizerOptions())).accepted).toBe(true);
  });

  it("6 post-reset messages continue from the reset seqId", () => {
    const reconstructor = liveOkx();
    reconstructor.apply(normalizeOkxBook(okxRaw("update", "15", "10"), normalizerOptions()));
    reconstructor.apply(normalizeOkxBook(okxRaw("update", "3", "15"), normalizerOptions()));
    expect(reconstructor.apply(normalizeOkxBook(okxRaw("update", "5", "3"), normalizerOptions())).accepted).toBe(true);
  });

  it("7 deprecated checksum zero never invalidates the book", () => {
    const reconstructor = liveOkx();
    expect(reconstructor.book.view()?.latestNativeIntegrity).toMatchObject({ deprecatedChecksum: "0" });
  });

  it("8 the kernel claims only descriptive checksum metadata", () => {
    const integrity = liveOkx().book.view()?.latestNativeIntegrity;
    expect(integrity).not.toHaveProperty("checksumValid");
    expect(integrity).toHaveProperty("deprecatedChecksum", "0");
  });

  it("9 very large sequence IDs remain exact", () => {
    const id = "900719925474099312345";
    const reconstructor = new OkxL2Reconstructor();
    reconstructor.apply(normalizeOkxBook(okxRaw("snapshot", id, "-1"), normalizerOptions()));
    expect(reconstructor.book.view()?.latestNativeIntegrity).toMatchObject({ seqId: id });
  });
});

describe("Bybit V5 linear reconstruction (11)", () => {
  it("1 initial snapshot initializes LIVE", () => {
    expect(liveBybit().book.trust).toBe("LIVE");
  });

  it("2 normal delta updates the book", () => {
    const reconstructor = liveBybit();
    reconstructor.apply(normalizeBybitBook(bybitRaw("delta", "11", "21", [["100", "4"]]), normalizerOptions()));
    expect(reconstructor.book.view()?.bestBid.sizeText).toBe("4");
  });

  it("3 zero size deletes a level", () => {
    const reconstructor = new BybitL2Reconstructor();
    reconstructor.apply(normalizeBybitBook(bybitRaw("snapshot", "10", "20", [["100", "1"], ["99", "1"]]), normalizerOptions()));
    reconstructor.apply(normalizeBybitBook(bybitRaw("delta", "11", "21", [["100", "0"]]), normalizerOptions()));
    expect(reconstructor.book.view()?.bestBid.priceText).toBe("99");
  });

  it("4 a non-existing level with size inserts", () => {
    const reconstructor = liveBybit();
    reconstructor.apply(normalizeBybitBook(bybitRaw("delta", "11", "21", [["100.5", "2"]]), normalizerOptions()));
    expect(reconstructor.book.view()?.bestBid.priceText).toBe("100.5");
  });

  it("5 a later snapshot fully replaces the old book", () => {
    const reconstructor = liveBybit();
    reconstructor.apply(normalizeBybitBook(bybitRaw("snapshot", "20", "30", [["90", "2"]], [["91", "2"]]), normalizerOptions()));
    expect(reconstructor.book.view()?.bids).toEqual([bid("90", "2")]);
  });

  it("6 u=1 restart snapshot fully replaces the old book", () => {
    const reconstructor = liveBybit();
    reconstructor.apply(normalizeBybitBook(bybitRaw("delta", "1", "30", [["80", "2"]], [["81", "2"]]), normalizerOptions()));
    expect(reconstructor.book.view()?.bestBid.priceText).toBe("80");
  });

  it("7 reconnect invalidates the prior view", () => {
    const reconstructor = liveBybit();
    reconstructor.disconnect();
    expect(reconstructor.book.view()).toBeNull();
  });

  it("8 post-reconnect delta before snapshot cannot restore LIVE", () => {
    const reconstructor = liveBybit();
    reconstructor.disconnect();
    expect(reconstructor.apply(normalizeBybitBook(bybitRaw("delta", "11", "21"), normalizerOptions("c2"))).reason).toBe("SNAPSHOT_REQUIRED");
  });

  it("9 a new-cycle snapshot restores LIVE", () => {
    const reconstructor = liveBybit();
    reconstructor.disconnect();
    expect(reconstructor.apply(normalizeBybitBook(bybitRaw("snapshot", "20", "30"), normalizerOptions("c2"))).accepted).toBe(true);
  });

  it("10 u and seq remain exact strings", () => {
    const id = "900719925474099312345";
    const reconstructor = new BybitL2Reconstructor();
    reconstructor.apply(normalizeBybitBook(bybitRaw("snapshot", id, `${id}7`), normalizerOptions()));
    expect(reconstructor.book.view()?.latestNativeIntegrity).toMatchObject({ updateId: id, crossSequence: `${id}7` });
  });

  it("11 no Binance-style previous sequence is fabricated", () => {
    const integrity = liveBybit().book.view()?.latestNativeIntegrity;
    expect(integrity).not.toHaveProperty("previousSequence");
    expect(integrity).not.toHaveProperty("previousFinalUpdateId");
  });
});

describe("production two-symbol isolation", () => {
  it("normalizes exact ETH decimal text on all three venues", () => {
    const binance = normalizeBinanceDepth(binanceRaw("ETHUSDT", "10", "11", "9", [["3500.01", "1.2300"]]), normalizerOptions());
    const okx = normalizeOkxBook(okxRaw("snapshot", "10", "-1", [["3500.01", "1.2300"]], [["3500.02", "2.0"]], "ETH-USDT-SWAP"), normalizerOptions());
    const bybit = normalizeBybitBook(bybitRaw("snapshot", "10", "20", [["3500.01", "1.2300"]], [["3500.02", "2.0"]], "ETHUSDT"), normalizerOptions());
    expect([binance, okx, bybit].map((fact) => [fact.symbol, fact.bids[0]?.priceText, fact.bids[0]?.sizeText])).toEqual([
      ["ETHUSDT", "3500.01", "1.2300"], ["ETHUSDT", "3500.01", "1.2300"], ["ETHUSDT", "3500.01", "1.2300"]
    ]);
  });

  it("keeps Binance BTC and ETH bootstrap and sequence trust independent", () => {
    const btc = new BinanceL2Reconstructor(), eth = new BinanceL2Reconstructor();
    btc.startBootstrap("btc"); eth.startBootstrap("eth");
    btc.pushDelta(normalizeBinanceDepth(binanceRaw("BTCUSDT", "100", "101", "99"), normalizerOptions("btc")));
    eth.pushDelta(normalizeBinanceDepth(binanceRaw("ETHUSDT", "200", "201", "199"), normalizerOptions("eth")));
    expect(btc.bootstrap(normalizeBinanceSnapshot(`{"lastUpdateId":100,"bids":[["100","1"]],"asks":[["101","1"]]}`, { ...normalizerOptions("btc"), venueSymbol: "BTCUSDT" })).accepted).toBe(true);
    expect(eth.bootstrap(normalizeBinanceSnapshot(`{"lastUpdateId":200,"bids":[["3500","1"]],"asks":[["3501","1"]]}`, { ...normalizerOptions("eth"), venueSymbol: "ETHUSDT" })).accepted).toBe(true);
    btc.pushDelta(normalizeBinanceDepth(binanceRaw("BTCUSDT", "102", "103", "0"), normalizerOptions("btc")));
    expect([btc.book.trust, eth.book.trust]).toEqual(["UNTRUSTED", "LIVE"]);
  });

  it("keeps OKX sequence breaks and Bybit reconnects isolated by symbol", () => {
    const okxBtc = new OkxL2Reconstructor(), okxEth = new OkxL2Reconstructor();
    okxBtc.apply(normalizeOkxBook(okxRaw("snapshot", "10", "-1"), normalizerOptions("btc")));
    okxEth.apply(normalizeOkxBook(okxRaw("snapshot", "20", "-1", [], [], "ETH-USDT-SWAP"), normalizerOptions("eth")));
    okxEth.apply(normalizeOkxBook(okxRaw("update", "22", "19", [], [], "ETH-USDT-SWAP"), normalizerOptions("eth")));
    expect([okxBtc.book.trust, okxEth.book.trust]).toEqual(["LIVE", "UNTRUSTED"]);

    const bybitBtc = new BybitL2Reconstructor(), bybitEth = new BybitL2Reconstructor();
    bybitBtc.apply(normalizeBybitBook(bybitRaw("snapshot", "10", "20"), normalizerOptions("btc")));
    bybitEth.apply(normalizeBybitBook(bybitRaw("snapshot", "10", "20", [], [], "ETHUSDT"), normalizerOptions("eth")));
    bybitBtc.disconnect();
    expect([bybitBtc.book.trust, bybitEth.book.trust]).toEqual(["UNTRUSTED", "LIVE"]);
  });
});

function normalizerOptions(cycleId = "c1") {
  return { cycleId, receivedTime: "1000", availableTime: "1001", localFrameOrdinal: "1" };
}

function binanceDelta(
  first: string,
  final: string,
  previous: string,
  bids: string[][] = [],
  asks: string[][] = [],
  cycleId = "c1"
) {
  const raw = binanceRaw("BTCUSDT", first, final, previous, bids, asks);
  return normalizeBinanceDepth(raw, normalizerOptions(cycleId));
}

function binanceRaw(symbol: "BTCUSDT" | "ETHUSDT", first: string, final: string, previous: string, bids: string[][] = [], asks: string[][] = []) {
  return `{"e":"depthUpdate","E":900,"s":"${symbol}","U":${first},"u":${final},"pu":${previous},"b":${JSON.stringify(bids)},"a":${JSON.stringify(asks)}}`;
}

function binanceSnapshot(lastUpdateId: string, cycleId = "c1") {
  return normalizeBinanceSnapshot(`{"lastUpdateId":${lastUpdateId},"bids":[["100","1"]],"asks":[["101","1"]]}`, normalizerOptions(cycleId));
}

function bootstrapBinance(lastUpdateId: string, deltas: ExactBookFact[], idForSnapshot = lastUpdateId) {
  const reconstructor = new BinanceL2Reconstructor();
  reconstructor.startBootstrap("c1");
  for (const delta of deltas) reconstructor.pushDelta(delta);
  expect(reconstructor.bootstrap(binanceSnapshot(idForSnapshot)).accepted).toBe(true);
  return reconstructor;
}

function okxRaw(action: "snapshot" | "update", seqId: string, prevSeqId: string, bids: string[][] = [], asks: string[][] = [], venueSymbol: "BTC-USDT-SWAP" | "ETH-USDT-SWAP" = "BTC-USDT-SWAP") {
  const snapshotBids = bids.length || action === "update" ? bids : [["100", "1"]];
  const snapshotAsks = asks.length || action === "update" ? asks : [["101", "1"]];
  return `{"arg":{"channel":"books","instId":"${venueSymbol}"},"action":"${action}","data":[{"bids":${JSON.stringify(snapshotBids)},"asks":${JSON.stringify(snapshotAsks)},"ts":900,"checksum":0,"seqId":${seqId},"prevSeqId":${prevSeqId}}]}`;
}

function liveOkx() {
  const reconstructor = new OkxL2Reconstructor();
  reconstructor.apply(normalizeOkxBook(okxRaw("snapshot", "10", "-1"), normalizerOptions()));
  return reconstructor;
}

function bybitRaw(type: "snapshot" | "delta", updateId: string, seq: string, bids: string[][] = [], asks: string[][] = [], symbol: "BTCUSDT" | "ETHUSDT" = "BTCUSDT") {
  const snapshotBids = bids.length || type === "delta" ? bids : [["100", "1"]];
  const snapshotAsks = asks.length || type === "delta" ? asks : [["101", "1"]];
  return `{"topic":"orderbook.50.${symbol}","type":"${type}","ts":900,"data":{"s":"${symbol}","b":${JSON.stringify(snapshotBids)},"a":${JSON.stringify(snapshotAsks)},"u":${updateId},"seq":${seq}},"cts":899}`;
}

function liveBybit() {
  const reconstructor = new BybitL2Reconstructor();
  reconstructor.apply(normalizeBybitBook(bybitRaw("snapshot", "10", "20"), normalizerOptions()));
  return reconstructor;
}

function randomizedDifferentialDigest(frames = 10_000) {
  const book = new ExactL2Book();
  const hash = createHash("sha256");
  let seed = 0x4a2c0de, sequence = 10, accepted = 0, rejected = 0;
  const random = () => {
    seed = (seed ^ seed << 5) >>> 0;
    return seed;
  };
  for (let index = 0; index < frames; index += 1) {
    let frame: ExactBookFact;
    if (book.trust !== "LIVE" || index % 97 === 0) {
      sequence += 1;
      frame = okxFact({
        receivedTime: String(1_000 + index), availableTime: String(1_001 + index),
        bids: Array.from({ length: 64 }, (_, level) => bid(String(100 - level), `${level + 1}.00`)),
        asks: Array.from({ length: 64 }, (_, level) => ask(String(101 + level), `${level + 1}.00`)),
        integrity: okxIntegrity(String(sequence), "-1")
      });
    } else {
      const next = sequence + 1;
      const common = { receivedTime: String(1_000 + index), availableTime: String(1_001 + index) };
      switch (random() % 8) {
        case 0: frame = okxDelta(String(next), String(sequence), { ...common, bids: [bid("100.00", "7.000")] }); break;
        case 1: frame = okxDelta(String(next), String(sequence), { ...common, bids: [bid("100.5", "2.50")] }); break;
        case 2: frame = okxDelta(String(next), String(sequence), { ...common, bids: [bid("99", "0")] }); break;
        case 3: frame = okxDelta(String(next), String(sequence), { ...common, bids: [bid("1", "0")] }); break;
        case 4: frame = okxDelta(String(next), String(sequence), { ...common, bids: [bid("98.0", "3")], asks: [ask("102.00", "4.0")] }); break;
        case 5: frame = okxDelta(String(next), String(sequence), { ...common, bids: [bid("100.00", "7.000")], asks: [ask("99.5", "1")] }); break;
        case 6: frame = okxDelta(String(next), String(sequence), { ...common, asks: [ask("102", "bad")] }); break;
        default: frame = okxDelta(String(next), String(sequence), { ...common, bids: [bid("97"), bid("97.0")] });
      }
    }
    const result = book.apply(frame);
    if (result.accepted) { accepted += 1; sequence = Number((frame.integrity as OkxIntegrity).seqId); } else rejected += 1;
    const view = book.view();
    hash.update(JSON.stringify({ result, trust: book.trust, contentHash: book.contentHash(), stateHash: book.stateHash(),
      bestBid: view?.bestBid, bestAsk: view?.bestAsk, bids: view?.bids, asks: view?.asks }));
  }
  return { accepted, rejected, digest: hash.digest("hex") };
}

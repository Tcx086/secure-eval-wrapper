import { describe, expect, it, vi } from "vitest";
import { runWsLiveSmoke, type LiveWebSocketLike, type WebSocketFactory } from "../live-smoke-runner";
import { L2LiveCanarySession, webSocketPayloadToUtf8Text } from "./live-canary";

describe("exact L2 live canary transport", () => {
  it("1 preserves a raw WebSocket string", () => {
    const raw = bybit("snapshot", "10", "20", [["50000.10", "1.2300"]], [["50001.20", "2"]]);
    expect(webSocketPayloadToUtf8Text(raw)).toBe(raw);
  });

  it("2 preserves a Buffer as exact UTF-8", () => {
    const raw = okx("snapshot", "10", "-1");
    expect(webSocketPayloadToUtf8Text(Buffer.from(raw, "utf8"))).toBe(raw);
  });

  it("3 captures receivedTime before normalization", () => {
    const h = harness([], true);
    h.session.onConnect({ venue: "bybit", cycleId: "c1", restEndpoint: null });
    send(h, "bybit", bybit("snapshot", "10", "20"));
    const frame = transcriptFrames(h.session)[0]!;
    expect(BigInt(frame.availableTime as string)).toBeGreaterThan(BigInt(frame.receivedTime as string));
  });

  it("4 captures availableTime after normalization", () => {
    const h = harness([], true);
    h.session.onConnect({ venue: "okx", cycleId: "c1", restEndpoint: null });
    send(h, "okx", okx("snapshot", "10", "-1"));
    expect(transcriptFrames(h.session)[0]).toMatchObject({ receivedTime: "1002", availableTime: "1003" });
  });

  it("5 passes the active cycleId into exact facts", () => {
    const h = harness();
    h.session.onConnect({ venue: "okx", cycleId: "c1", restEndpoint: null });
    send(h, "okx", okx("snapshot", "10", "-1"), "c1");
    send(h, "okx", okx("update", "11", "10"), "c2");
    expect(venue(h.session, "okx")).toMatchObject({ cycleMismatches: 1, finalTrustedViewAvailable: false });
  });

  it("6 disconnect invalidates a TrustedBookView", () => {
    const h = harness();
    h.session.onConnect({ venue: "bybit", cycleId: "c1", restEndpoint: null });
    send(h, "bybit", bybit("snapshot", "10", "20"));
    h.session.onDisconnect({ venue: "bybit", cycleId: "c1" });
    expect(venue(h.session, "bybit")).toMatchObject({ finalTrustState: "UNTRUSTED", finalTrustedViewAvailable: false });
  });

  it("7 books-only subscribes to no trade or context channel", async () => {
    const { factory, sockets } = fakeSockets((socket) => {
      socket.emit("open");
      socket.emit("message", bybit("snapshot", "10", "20"));
    });
    await runWsLiveSmoke({ venues: ["bybit"], symbols: ["BTC"], booksOnly: true, maxMessages: 1, closeGraceMs: 0, socketFactory: factory });
    expect(JSON.parse(sockets[0]!.sent[0]!).args).toEqual(["orderbook.50.BTCUSDT"]);
  });

  it("8 leaves existing tradeOnly behavior unchanged", async () => {
    const { factory, sockets } = fakeSockets((socket) => {
      socket.emit("open");
      socket.emit("message", JSON.stringify({ topic: "publicTrade.BTCUSDT", type: "snapshot", ts: 1, data: [] }));
    });
    await runWsLiveSmoke({ venues: ["bybit"], symbols: ["BTC"], tradeOnly: true, maxMessages: 1, closeGraceMs: 0, socketFactory: factory });
    expect(JSON.parse(sockets[0]!.sent[0]!).args).toEqual(["publicTrade.BTCUSDT"]);
  });

  it("9 rejects books-only plus tradeOnly", async () => {
    await expect(runWsLiveSmoke({ booksOnly: true, tradeOnly: true })).rejects.toThrow("cannot both");
  });

  it("10 buffers Binance deltas while exact REST text is pending", () => {
    let resolve!: (value: { rawText: string; receivedTime: string }) => void;
    const h = harness([], false, () => new Promise((done) => { resolve = done; }));
    h.session.onConnect({ venue: "binance", cycleId: "c1", restEndpoint: "https://example.test/depth" });
    send(h, "binance", binance("100", "101", "99"));
    expect(venue(h.session, "binance")).toMatchObject({ untrustedFrameSamples: 1, finalTrustedViewAvailable: false });
    resolve({ rawText: snapshot("100"), receivedTime: String(h.now()) });
  });

  it("11 never round-trips REST lastUpdateId through Number", async () => {
    const id = "900719925474099312345";
    const h = harness([snapshot(id)]);
    h.session.onConnect({ venue: "binance", cycleId: "c1", restEndpoint: "https://example.test/depth" });
    send(h, "binance", binance(id, "900719925474099312346", "900719925474099312344"));
    await settle();
    expect(venue(h.session, "binance")).toMatchObject({ binanceBootstrapSuccess: 1, finalTrustedViewAvailable: true });
  });

  it("12 reaches LIVE after a successful Binance bootstrap", async () => {
    const h = harness([snapshot("100")]);
    h.session.onConnect({ venue: "binance", cycleId: "c1", restEndpoint: "https://example.test/depth" });
    send(h, "binance", binance("100", "101", "99"));
    await settle();
    expect(venue(h.session, "binance")).toMatchObject({ liveEntries: 1, binanceAppliedBufferedDeltas: 1, finalTrustState: "LIVE" });
  });

  it("13 never emits a trusted view after failed Binance bootstrap", async () => {
    const h = harness([snapshot("100"), snapshot("100")]);
    h.session.onConnect({ venue: "binance", cycleId: "c1", restEndpoint: "https://example.test/depth" });
    send(h, "binance", binance("200", "201", "199"));
    await settle();
    expect(venue(h.session, "binance")).toMatchObject({ binanceBootstrapAttempts: 2, binanceBootstrapSuccess: 0, finalTrustedViewAvailable: false });
  });

  it("14 invalidates Binance trust on a pu break", async () => {
    const h = harness([snapshot("100"), snapshot("200")]);
    h.session.onConnect({ venue: "binance", cycleId: "c1", restEndpoint: "https://example.test/depth" });
    send(h, "binance", binance("100", "101", "99"));
    await settle();
    send(h, "binance", binance("102", "103", "0"));
    expect(venue(h.session, "binance")).toMatchObject({ sequenceMismatches: 1, finalTrustedViewAvailable: false });
  });

  it("15 restores Binance LIVE through bounded resync", async () => {
    const h = harness([snapshot("100"), snapshot("200")]);
    h.session.onConnect({ venue: "binance", cycleId: "c1", restEndpoint: "https://example.test/depth" });
    send(h, "binance", binance("100", "101", "99"));
    await settle();
    send(h, "binance", binance("102", "103", "0"));
    send(h, "binance", binance("200", "201", "199"));
    await settle();
    expect(venue(h.session, "binance")).toMatchObject({ binanceResyncAttempts: 1, binanceResyncSuccess: 1, finalTrustState: "LIVE" });
  });

  it("16 applies exact OKX snapshot and update frames", () => {
    const h = harness();
    h.session.onConnect({ venue: "okx", cycleId: "c1", restEndpoint: null });
    send(h, "okx", okx("snapshot", "10", "-1"));
    send(h, "okx", okx("update", "15", "10", [["50000", "2"]], []));
    expect(venue(h.session, "okx")).toMatchObject({ okxSnapshots: 1, okxUpdates: 1, applyAccepted: 2, finalTrustState: "LIVE" });
  });

  it("17 counts checksum zero but never rejects it", () => {
    const h = harness();
    h.session.onConnect({ venue: "okx", cycleId: "c1", restEndpoint: null });
    send(h, "okx", okx("snapshot", "10", "-1", undefined, undefined, "0"));
    expect(venue(h.session, "okx")).toMatchObject({ okxDeprecatedChecksumZero: 1, applyRejected: 0 });
  });

  it("18 counts the legal OKX same-sequence heartbeat", () => {
    const h = liveOkx();
    send(h, "okx", okx("update", "10", "10", [], []));
    expect(venue(h.session, "okx")).toMatchObject({ okxSameSequenceHeartbeats: 1, finalTrustState: "LIVE" });
  });

  it("19 counts the legal OKX maintenance reset", () => {
    const h = liveOkx();
    send(h, "okx", okx("update", "3", "10", [], []));
    expect(venue(h.session, "okx")).toMatchObject({ okxMaintenanceSequenceResets: 1, finalTrustState: "LIVE" });
  });

  it("20 invalidates OKX on sequence mismatch", () => {
    const h = liveOkx();
    send(h, "okx", okx("update", "15", "9", [], []));
    expect(venue(h.session, "okx")).toMatchObject({ okxSequenceMismatches: 1, finalTrustedViewAvailable: false });
  });

  it("21 applies Bybit snapshot and delta frames", () => {
    const h = harness();
    h.session.onConnect({ venue: "bybit", cycleId: "c1", restEndpoint: null });
    send(h, "bybit", bybit("snapshot", "10", "20"));
    send(h, "bybit", bybit("delta", "11", "21", [["50000", "3"]], []));
    expect(venue(h.session, "bybit")).toMatchObject({ bybitSnapshots: 1, bybitDeltas: 1, applyAccepted: 2 });
  });

  it("22 fully replaces the Bybit book on a later snapshot", () => {
    const h = liveBybit();
    send(h, "bybit", bybit("snapshot", "20", "30", [["49000", "1"]], [["49001", "1"]]));
    expect(venue(h.session, "bybit")).toMatchObject({ finalBestBid: "49000", finalBestAsk: "49001", finalBidDepth: 1, bybitUpdateIdNonAdvance: 0 });
  });

  it("23 treats Bybit u=1 as a restart snapshot", () => {
    const h = liveBybit();
    send(h, "bybit", bybit("delta", "1", "30", [["48000", "1"]], [["48001", "1"]]));
    expect(venue(h.session, "bybit")).toMatchObject({ bybitRestartSnapshotsU1: 1, finalBestBid: "48000", finalTrustState: "LIVE" });
  });

  it("24 invalidates Bybit on reconnect close", () => {
    const h = liveBybit();
    h.session.onDisconnect({ venue: "bybit", cycleId: "c1" });
    expect(venue(h.session, "bybit")).toMatchObject({ finalTrustedViewAvailable: false, bybitTrustLosses: 1 });
  });

  it("25 computes trusted ratios deterministically under an injected clock", () => {
    const h = harness();
    h.session.onConnect({ venue: "bybit", cycleId: "c1", restEndpoint: null });
    send(h, "bybit", bybit("delta", "9", "19"));
    send(h, "bybit", bybit("snapshot", "10", "20"));
    send(h, "bybit", bybit("delta", "11", "21", [["50000", "2"]], []));
    expect(venue(h.session, "bybit")).toMatchObject({ trustedFrameRatio: 2 / 3, postFirstLiveTrustedRatio: 1 });
  });

  it("26 reports accurate final trust and view fields", () => {
    const h = liveBybit();
    expect(venue(h.session, "bybit")).toMatchObject({ finalTrustState: "LIVE", finalTrustedViewAvailable: true, finalBestBid: "50000", finalBestAsk: "50001" });
  });

  it("threads the existing ActiveSocket cycle into the exact adapter", async () => {
    const h = harness([], true);
    const { factory } = fakeSockets((socket) => {
      socket.emit("open");
      socket.emit("message", bybit("snapshot", "10", "20"));
    });
    const report = await runWsLiveSmoke({
      venues: ["bybit"], symbols: ["BTC"], booksOnly: true, l2Canary: h.session,
      maxMessages: 1, closeGraceMs: 0, socketFactory: factory, now: h.now
    });
    const exact = report.l2Canary!.venues[0]!;
    const frame = transcriptFrames(h.session)[0]!;
    expect(frame.cycleId).toBe(exact.cycleIdsObserved[0]);
    expect(report.l2Canary!.replay?.validated).toBe(true);
  });

  it("waits one bounded window for the delta covering a fresh Binance snapshot", async () => {
    vi.useFakeTimers();
    let tick = 0;
    const now = () => 1000 + tick++;
    const session = new L2LiveCanarySession({
      now,
      retryDelayMs: 0,
      restTextFetcher: async () => ({ rawText: snapshot("100"), receivedTime: String(now()) })
    });
    const h = { session, now };
    session.onConnect({ venue: "binance", cycleId: "c1", restEndpoint: "https://example.test/depth" });
    send(h, "binance", binance("90", "99", "89"));
    await settle();
    send(h, "binance", binance("100", "101", "99"));
    await vi.advanceTimersByTimeAsync(250);
    expect(venue(session, "binance")).toMatchObject({ binanceBootstrapSuccess: 1, binanceDiscardedObsoleteDeltas: 1, finalTrustState: "LIVE" });
    vi.useRealTimers();
  });

  it("fails Binance bootstrap closed when no covering delta arrives before the bounded window", async () => {
    vi.useFakeTimers();
    let tick = 0;
    const now = () => 1000 + tick++;
    const session = new L2LiveCanarySession({
      now,
      retryDelayMs: 0,
      alignmentDelayMs: 999_999,
      restTextFetcher: async () => ({ rawText: snapshot("100"), receivedTime: String(now()) })
    });
    const h = { session, now };
    session.onConnect({ venue: "binance", cycleId: "c1", restEndpoint: "https://example.test/depth" });
    send(h, "binance", binance("200", "201", "199"));
    await settle();
    await vi.advanceTimersByTimeAsync(500);
    await settle();
    expect(venue(session, "binance")).toMatchObject({
      binanceBootstrapAttempts: 2,
      binanceBootstrapSuccess: 0,
      binanceBootstrapFailures: 2,
      finalTrustState: "UNTRUSTED",
      finalTrustedViewAvailable: false
    });
    vi.useRealTimers();
  });
});

type Harness = { session: L2LiveCanarySession; now: () => number };

function harness(restBodies: string[] = [], transcript = false, fetcher?: () => Promise<{ rawText: string; receivedTime: string }>): Harness {
  let tick = 0;
  const now = () => 1000 + tick++;
  const bodies = [...restBodies];
  const session = new L2LiveCanarySession({
    now,
    retryDelayMs: 0,
    alignmentDelayMs: 0,
    captureTranscript: transcript,
    restTextFetcher: fetcher ?? (async () => ({ rawText: bodies.shift() ?? snapshot("100"), receivedTime: String(now()) }))
  });
  return { session, now };
}

function send(h: Harness, venueName: "binance" | "okx" | "bybit", payload: string | Buffer, cycleId = "c1"): void {
  h.session.onRawFrame({ venue: venueName, cycleId, receivedTime: String(h.now()), payload });
}

function venue(session: L2LiveCanarySession, name: string) {
  return session.report().venues.find((item) => item.venue === name)!;
}

function transcriptFrames(session: L2LiveCanarySession): Record<string, unknown>[] {
  return session.transcriptText().trim().split("\n").map((line) => JSON.parse(line)).filter((line) => line.kind === "frame");
}

async function settle(): Promise<void> {
  for (let index = 0; index < 12; index += 1) await Promise.resolve();
}

function liveOkx(): Harness {
  const h = harness();
  h.session.onConnect({ venue: "okx", cycleId: "c1", restEndpoint: null });
  send(h, "okx", okx("snapshot", "10", "-1"));
  return h;
}

function liveBybit(): Harness {
  const h = harness();
  h.session.onConnect({ venue: "bybit", cycleId: "c1", restEndpoint: null });
  send(h, "bybit", bybit("snapshot", "10", "20"));
  return h;
}

function binance(first: string, final: string, previous: string): string {
  return `{"stream":"btcusdt@depth@100ms","data":{"e":"depthUpdate","E":900,"s":"BTCUSDT","U":${first},"u":${final},"pu":${previous},"b":[["50000","1"]],"a":[["50001","1"]]}}`;
}

function snapshot(lastUpdateId: string): string {
  return `{"lastUpdateId":${lastUpdateId},"bids":[["50000","1"]],"asks":[["50001","1"]]}`;
}

function okx(action: "snapshot" | "update", seqId: string, prevSeqId: string, bids?: string[][], asks?: string[][], checksum = "0"): string {
  const b = bids ?? (action === "snapshot" ? [["50000", "1"]] : []);
  const a = asks ?? (action === "snapshot" ? [["50001", "1"]] : []);
  return `{"arg":{"channel":"books","instId":"BTC-USDT-SWAP"},"action":"${action}","data":[{"bids":${JSON.stringify(b)},"asks":${JSON.stringify(a)},"ts":900,"checksum":${checksum},"seqId":${seqId},"prevSeqId":${prevSeqId}}]}`;
}

function bybit(type: "snapshot" | "delta", updateId: string, sequence: string, bids?: string[][], asks?: string[][]): string {
  const b = bids ?? (type === "snapshot" ? [["50000", "1"]] : []);
  const a = asks ?? (type === "snapshot" ? [["50001", "1"]] : []);
  return `{"topic":"orderbook.50.BTCUSDT","type":"${type}","ts":900,"data":{"s":"BTCUSDT","b":${JSON.stringify(b)},"a":${JSON.stringify(a)},"u":${updateId},"seq":${sequence}},"cts":899}`;
}

class FakeSocket implements LiveWebSocketLike {
  readonly sent: string[] = [];
  private readonly listeners = new Map<string, ((...args: unknown[]) => void)[]>();
  on(event: string, listener: (...args: unknown[]) => void): unknown {
    this.listeners.set(event, [...(this.listeners.get(event) ?? []), listener]);
    return this;
  }
  send(data: string): void { this.sent.push(data); }
  close(): void { this.emit("close", 1000, "test"); }
  emit(event: string, ...args: unknown[]): void { for (const listener of this.listeners.get(event) ?? []) listener(...args); }
}

function fakeSockets(schedule: (socket: FakeSocket) => void): { factory: WebSocketFactory; sockets: FakeSocket[] } {
  const sockets: FakeSocket[] = [];
  return {
    sockets,
    factory: () => {
      const socket = new FakeSocket();
      sockets.push(socket);
      queueMicrotask(() => schedule(socket));
      return socket;
    }
  };
}

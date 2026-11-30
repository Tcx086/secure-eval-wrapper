import { EventEmitter } from "node:events";
import { afterEach, describe, expect, it, vi } from "vitest";
import { runWsLiveSmoke, type WsLiveSmokeVenue } from "./live-smoke-runner";
import { L2LiveCanarySession } from "./l2/live-canary";

class Socket extends EventEmitter {
  sent: string[] = [];
  send(data: string) { this.sent.push(data); }
  close(code = 1000, reason = "local") { this.emit("close", code, reason); }
  terminate() { this.close(1006, "transport"); }
}

function book(venue: WsLiveSmokeVenue, n = 100) {
  const bids = [["50000", "1"]], asks = [["50001", "1"]];
  if (venue === "binance") return JSON.stringify({ e: "depthUpdate", E: Date.now(), T: Date.now(), s: "BTCUSDT", U: n, u: n + 1, pu: n - 1, b: bids, a: asks });
  if (venue === "okx") return JSON.stringify({ arg: { channel: "books", instId: "BTC-USDT-SWAP" }, action: "snapshot", data: [{ ts: String(Date.now()), seqId: n, prevSeqId: -1, bids, asks }] });
  return JSON.stringify({ topic: "orderbook.50.BTCUSDT", type: "snapshot", ts: Date.now(), data: { s: "BTCUSDT", u: n, seq: n, b: bids, a: asks } });
}

function harness(venue: WsLiveSmokeVenue = "bybit", duration = 10_000, failAttempts = 0, manualReconnect = false) {
  vi.useFakeTimers(); vi.setSystemTime(100_000);
  const sockets: Socket[] = [], events: Record<string, unknown>[] = [];
  const controller = new AbortController();
  const rest = vi.fn(async () => ({ rawText: JSON.stringify({ lastUpdateId: 100, bids: [["50000", "1"]], asks: [["50001", "1"]] }), receivedTime: String(Date.now()) }));
  const session = new L2LiveCanarySession({ restTextFetcher: rest, alignmentDelayMs: 0, captureTranscript: true });
  const done = runWsLiveSmoke({ venues: [venue], symbols: ["BTC"], booksOnly: true, operationalSession: true, reconnectRandom: () => 0,
    maxRuntimeMs: duration, closeGraceMs: 0, signal: controller.signal, l2Canary: session,
    diagnosticSink: (event) => events.push(event), socketFactory: () => {
      const socket = new Socket(); sockets.push(socket);
      const index = sockets.length;
      setTimeout(() => {
        if (manualReconnect && index > 1) return;
        if (index > 1 && index <= failAttempts + 1) { socket.emit("error", new Error("offline")); socket.close(); }
        else { socket.emit("open"); socket.emit("message", book(venue)); }
      }, 0);
      return socket;
    } });
  return { sockets, events, controller, session, rest, done };
}

describe("operational source lifecycle", () => {
  afterEach(() => { vi.clearAllTimers(); vi.useRealTimers(); });

  it("OKX trade reconnect needs current connection ACK and trades, independent of L2", async () => {
    vi.useFakeTimers(); vi.setSystemTime(100000);
    const sockets: Socket[] = [], events: Record<string, unknown>[] = [];
    const controller = new AbortController();
    const done = runWsLiveSmoke({ venues: ["okx"], symbols: ["BTC"], tradeOnly: true, operationalSession: true, reconnectRandom: () => 0,
      signal: controller.signal, maxRuntimeMs: 120000, closeGraceMs: 0, diagnosticSink: event => events.push(event),
      socketFactory: () => { const socket = new Socket(); sockets.push(socket); return socket; } });
    const ack = JSON.stringify({ event: "subscribe", arg: { channel: "trades", instId: "BTC-USDT-SWAP" } });
    const trade = () => JSON.stringify({ arg: { channel: "trades", instId: "BTC-USDT-SWAP" }, data: [{ instId: "BTC-USDT-SWAP", tradeId: String(Date.now()), px: "60000", sz: "1", side: "buy", ts: String(Date.now()) }] });
    sockets[0]!.emit("open"); sockets[0]!.emit("message", ack); sockets[0]!.emit("message", trade());
    sockets[0]!.close(1006, "reset"); await vi.advanceTimersByTimeAsync(1001);
    sockets[1]!.emit("open"); sockets[1]!.emit("message", ack);
    await vi.advanceTimersByTimeAsync(30000);
    expect(events.some(event => event.event_type === "SOURCE_RECOVERY" && event.result === "RECOVERED")).toBe(false);
    expect(sockets).toHaveLength(2); // No L2 watchdog imposed on a quiet trade stream.
    sockets[1]!.emit("message", trade()); await vi.advanceTimersByTimeAsync(1000);
    expect(events.find(event => event.event_type === "SOURCE_RECOVERY")).toMatchObject({ result: "RECOVERED", capability: "TRADE_TAPE", evidence: "CURRENT_CONNECTION_ACK_AND_TRADES" });
    expect(events.find(event => event.event_type === "WS_CLOSE")).toMatchObject({ close_code: 1006 });
    controller.abort(); await vi.advanceTimersByTimeAsync(1);
    expect((await done).venues[0]!.transportInterruptions).toBe(1);
  });

  it("R1/R2/R3/R6: hours-old run gives a fresh attempt handshake and bootstrap grace", async () => {
    const h = harness("bybit", 20_000_000, 0, true);
    await vi.advanceTimersByTimeAsync(1);
    vi.setSystemTime(Date.now() + 10_800_000);
    h.sockets[0]!.emit("message", book("bybit", 200));
    const historical = h.session.sourceHealth()[0]!.lastBookFrameAt;
    h.sockets[0]!.close(1006);
    expect(h.session.sourceHealth()[0]!.live).toBe(false);
    await vi.advanceTimersByTimeAsync(15_000);
    expect(h.sockets).toHaveLength(2);
    expect(h.session.sourceHealth()[0]).toMatchObject({ lastBookFrameAt: historical, currentCycleLastBookFrameAt: null });
    h.sockets[1]!.emit("open");
    await vi.advanceTimersByTimeAsync(15_000);
    expect(h.sockets).toHaveLength(2);
    expect(h.session.sourceHealth()[0]!.live).toBe(false);
    h.sockets[1]!.emit("message", book("bybit", 300));
    await vi.advanceTimersByTimeAsync(1001);
    expect(h.session.sourceHealth()[0]!.live).toBe(true);
    await vi.advanceTimersByTimeAsync(10_000);
    expect(h.events.filter(e => e.event_type === "SOURCE_RECOVERY").at(-1)).toMatchObject({ result: "RECOVERED" });
    h.controller.abort(); await vi.advanceTimersByTimeAsync(1); await h.done;
  });

  it("R7: a fresh snapshot near the episode deadline cancels failure", async () => {
    const h = harness("bybit", 120_000, 0, true);
    await vi.advanceTimersByTimeAsync(1); h.sockets[0]!.close(1006);
    await vi.advanceTimersByTimeAsync(58_000);
    const socket = h.sockets.at(-1)!;
    socket.emit("open"); socket.emit("message", book("bybit", 300));
    await vi.advanceTimersByTimeAsync(5000);
    expect(h.session.sourceHealth()[0]!.live).toBe(true);
    expect(h.events.filter(e => e.result === "FAILED").length).toBeLessThanOrEqual(1);
    h.controller.abort(); await vi.advanceTimersByTimeAsync(1);
    expect((await h.done).stopReason).toBe("user_interrupt");
  });

  it("stops normally at the requested deadline and clears timers", async () => {
    const h = harness();
    await vi.advanceTimersByTimeAsync(10_001);
    expect(await h.done).toMatchObject({ stopReason: "max_runtime_reached" });
    expect((await h.done).durationMs).toBeGreaterThanOrEqual(10_000);
    expect(h.sockets).toHaveLength(1);
    expect(vi.getTimerCount()).toBe(0);
  });

  for (const venue of ["binance", "okx", "bybit"] as const) it(`${venue}: close at 20%, new cycle and fresh bootstrap, replay preserves gap`, async () => {
    const h = harness(venue);
    await vi.advanceTimersByTimeAsync(2000);
    expect(h.session.sourceHealth()[0]!.live).toBe(true);
    h.sockets[0]!.close(1006, "remote reset");
    expect(h.session.sourceHealth()[0]!.live).toBe(false);
    await vi.advanceTimersByTimeAsync(1001);
    expect(h.session.sourceHealth()[0]!.live).toBe(true);
    expect(h.sockets).toHaveLength(2);
    const before = h.session.report().venues[0]!.bookFramesObserved;
    h.sockets[0]!.emit("message", book(venue, 999));
    h.sockets[0]!.emit("error", new Error("late"));
    h.sockets[0]!.close();
    h.sockets[0]!.emit("open");
    expect(h.session.report().venues[0]!.bookFramesObserved).toBe(before);
    await vi.advanceTimersByTimeAsync(7001);
    const report = await h.done;
    expect(report.stopReason).toBe("max_runtime_reached");
    expect(report.l2Canary?.replay?.validated).toBe(true);
    expect(report.l2Canary?.venues[0]).toMatchObject({ liveEntries: 2, cycleMismatches: 0, sequenceMismatches: 0 });
    expect(report.l2Canary!.venues[0]!.longestSourceGapMs).toBeGreaterThanOrEqual(250);
    if (venue === "binance") expect(h.rest).toHaveBeenCalledTimes(2);
    expect(h.events.filter((event) => event.event_type === "WS_RECONNECT_SCHEDULED")).toHaveLength(1);
    expect(vi.getTimerCount()).toBe(0);
  });

  it("error then close schedules one reconnect", async () => {
    const h = harness(); await vi.advanceTimersByTimeAsync(2000);
    h.sockets[0]!.emit("error", Object.assign(new Error("reset"), { code: "ECONNRESET" }));
    h.sockets[0]!.close(1006, "reset");
    await vi.advanceTimersByTimeAsync(8001); await h.done;
    expect(h.sockets).toHaveLength(2);
    expect(h.events.filter((event) => event.event_type === "WS_RECONNECT_SCHEDULED")).toHaveLength(1);
    expect(h.events.find((event) => event.event_type === "WS_CLOSE")).toMatchObject({ close_code: 1006, preceding_error: "reset" });
  });

  it("three reconnect failures use bounded backoff then recover", async () => {
    const h = harness("bybit", 35_000, 3); await vi.advanceTimersByTimeAsync(2000);
    h.sockets[0]!.close(); await vi.advanceTimersByTimeAsync(33_001);
    expect((await h.done).stopReason).toBe("max_runtime_reached");
    expect(h.sockets).toHaveLength(5);
    expect(h.events.filter((event) => event.event_type === "WS_RECONNECT_SCHEDULED").map((event) => event.backoff_delay_ms)).toEqual([1000, 2000, 5000, 15000]);
  });

  it("accounts for 60 seconds of source loss without abandoning the worker", async () => {
    const h = harness("bybit", 120_000, 100); await vi.advanceTimersByTimeAsync(2000);
    h.sockets[0]!.close(); await vi.advanceTimersByTimeAsync(61_001);
    expect(h.events.some(e => e.event_type === "SOURCE_RECOVERY" && e.result === "FAILED")).toBe(true);
    h.controller.abort(); await vi.advanceTimersByTimeAsync(1);
    expect((await h.done).stopReason).toBe("user_interrupt");
    expect(vi.getTimerCount()).toBe(0);
  });

  it("shutdown cancels a pending reconnect", async () => {
    const h = harness(); await vi.advanceTimersByTimeAsync(2000);
    h.sockets[0]!.close(); h.controller.abort(); await vi.advanceTimersByTimeAsync(10_000);
    expect((await h.done).stopReason).toBe("user_interrupt");
    expect(h.sockets).toHaveLength(1);
    expect(vi.getTimerCount()).toBe(0);
  });

  it("an open socket without book progress reconnects and keeps retrying", async () => {
    const h = harness("bybit", 120_000, 100);
    await vi.advanceTimersByTimeAsync(82_000);
    expect(h.events.some(e => e.event_type === "SOURCE_RECOVERY" && e.result === "FAILED")).toBe(true);
    h.controller.abort(); await vi.advanceTimersByTimeAsync(1);
    expect((await h.done).stopReason).toBe("user_interrupt");
    expect(h.events.some((event) => event.event_type === "SOURCE_STALL")).toBe(true);
  });

  it("two-hour equivalent cycles retain a fixed timer/listener budget", async () => {
    const h = harness("bybit", 7_200_000);
    await vi.advanceTimersByTimeAsync(1);
    for (let cycle = 0; cycle < 360; cycle += 1) {
      const current = h.sockets.at(-1)!;
      current.emit("message", book("bybit", 100 + cycle));
      await vi.advanceTimersByTimeAsync(19_000);
      current.close();
      await vi.advanceTimersByTimeAsync(1000);
      expect(vi.getTimerCount()).toBeLessThanOrEqual(3);
      expect(h.sockets.at(-1)!.listenerCount("message")).toBe(1);
      expect(h.sockets.at(-1)!.listenerCount("error")).toBe(1);
    }
    await vi.advanceTimersByTimeAsync(2);
    expect((await h.done).stopReason).toBe("max_runtime_reached");
    expect(vi.getTimerCount()).toBe(0);
  });
});

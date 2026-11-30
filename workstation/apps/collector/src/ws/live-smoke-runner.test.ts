import { afterEach, describe, expect, it, vi } from "vitest";
import {
  runWsLiveSmoke,
  type LiveWebSocketLike,
  type WebSocketFactory,
  type WsLiveSmokeVenue,
  type WsLiveSmokeReport
} from "./live-smoke-runner";
import { renderWsLiveSmokeMarkdown } from "./live-smoke-report";

type Listener = (...args: unknown[]) => void;

class FakeSocket implements LiveWebSocketLike {
  readonly sent: string[] = [];
  closeCalls = 0;
  onSend: ((data: string) => void) | null = null;
  private readonly listeners = new Map<string, Listener[]>();

  constructor(
    readonly url: string,
    readonly venue: WsLiveSmokeVenue
  ) {}

  on(event: string, listener: Listener): this {
    this.listeners.set(event, [...(this.listeners.get(event) ?? []), listener]);
    return this;
  }

  send(data: string): void {
    this.sent.push(data);
    this.onSend?.(data);
  }

  close(): void {
    this.closeCalls += 1;
    this.emit("close", 1000, "bounded smoke complete");
  }

  emit(event: string, ...args: unknown[]) {
    for (const listener of this.listeners.get(event) ?? []) {
      listener(...args);
    }
  }
}

describe("ws live smoke runner", () => {
  afterEach(() => vi.useRealTimers());

  it("uses separate current Binance PUBLIC and MARKET combined routes", async () => {
    const { factory, sockets } = fakeSocketFactory((socket) => {
      socket.emit("open");
      if (socket.url.includes("/public/")) socket.emit("message", JSON.stringify(binanceDepthMessage()));
      if (socket.url.includes("/market/")) socket.emit("message", JSON.stringify(binanceTradeMessage()));
    });

    const report = await runWsLiveSmoke({
      venues: ["binance"],
      symbols: ["BTC"],
      maxMessages: 2,
      maxRuntimeMs: 1_000,
      closeGraceMs: 0,
      socketFactory: factory,
      restFetcher: fakeBinanceRestFetcher,
      now: fixedNow()
    });

    expect(sockets.map((socket) => socket.url).sort()).toEqual([
      "wss://fstream.binance.com/market/stream?streams=btcusdt@aggTrade/btcusdt@markPrice@1s",
      "wss://fstream.binance.com/public/stream?streams=btcusdt@depth@100ms"
    ]);
    expect(report.venues[0]).toMatchObject({ bookMessagesNormalized: 1, tradeMessagesNormalized: 1 });
  });

  it("routes trade-only Binance to MARKET and preserves raw/combined parsing, identity, and causal availability", async () => {
    const emitted: Array<{ tradeId: string | null; receivedAt: string; availableAt: string }> = [];
    const { factory, sockets } = fakeSocketFactory((socket) => {
      socket.emit("open");
      socket.emit("message", JSON.stringify(binanceTradeMessage().data));
    });

    await runWsLiveSmoke({
      venues: ["binance"],
      symbols: ["BTC", "ETH"],
      tradeOnly: true,
      maxMessages: 1,
      maxRuntimeMs: 1_000,
      closeGraceMs: 0,
      socketFactory: factory,
      now: fixedNow(),
      normalizedTradeSink: ({ event, availableAt }) => emitted.push({ tradeId: event.tradeId, receivedAt: event.receivedAt, availableAt })
    });

    expect(sockets).toHaveLength(1);
    expect(sockets[0]?.url).toBe("wss://fstream.binance.com/market/stream?streams=btcusdt@aggTrade/ethusdt@aggTrade");
    expect(emitted[0]?.tradeId).toBe("12345");
    expect(Date.parse(emitted[0]!.availableAt)).toBeGreaterThanOrEqual(Date.parse(emitted[0]!.receivedAt));
  });

  it("consumes fake Binance messages and produces normalized counts", async () => {
    const { factory } = fakeSocketFactory((socket) => {
      socket.emit("open");
      if (socket.url.includes("/public/")) socket.emit("message", JSON.stringify(binanceDepthMessage()));
      if (socket.url.includes("/market/")) socket.emit("message", JSON.stringify(binanceTradeMessage()));
    });

    const report = await runWsLiveSmoke({
      venues: ["binance"],
      symbols: ["BTC"],
      maxMessages: 2,
      maxRuntimeMs: 1_000,
      closeGraceMs: 0,
      socketFactory: factory,
      restFetcher: fakeBinanceRestFetcher,
      now: fixedNow()
    });

    expect(report.stopReason).toBe("max_message_count_reached");
    expect(report.venues[0]).toMatchObject({
      exchange: "binance",
      messagesReceived: 2,
      bookMessagesNormalized: 1,
      tradeMessagesNormalized: 1,
      normalizationErrors: 0
    });
  });

  it("bootstraps Binance with a REST snapshot and aligns a buffered depth delta", async () => {
    const { factory } = fakeSocketFactory((socket) => {
      socket.emit("open");
      if (socket.url.includes("/public/")) socket.emit("message", JSON.stringify(binanceDepthMessage()));
    });

    const report = await runWsLiveSmoke({
      venues: ["binance"],
      symbols: ["BTC"],
      maxMessages: 1,
      maxRuntimeMs: 1_000,
      closeGraceMs: 0,
      socketFactory: factory,
      restFetcher: fakeBinanceRestFetcher,
      now: fixedNow()
    });

    expect(report.venues[0]).toMatchObject({
      restBootstrapRequests: 1,
      restBootstrapSucceeded: 1,
      restBootstrapFailed: 0,
      bootstrapBufferedDeltas: 1,
      bootstrapAlignedDeltas: 1,
      bootstrapAlignmentFailures: 0
    });
    expect(report.venues[0]?.finalBookQuality[0]).toMatchObject({
      status: "healthy",
      sequence: 105,
      previousSequence: 100
    });
    expect(report.venues[0]?.finalBookQuality[0]?.lastRestSnapshotAt).not.toBeNull();
    expect(report.venues[0]?.venueDataQuality.warnings).toEqual([]);
  });

  it("consumes fake Hyperliquid messages and produces normalized counts", async () => {
    const { factory, sockets } = fakeSocketFactory((socket) => {
      socket.emit("open");
      socket.emit("message", JSON.stringify({ channel: "subscriptionResponse", data: { method: "subscribe" } }));
      socket.emit("message", JSON.stringify(hyperliquidL2BookMessage()));
      socket.emit("message", JSON.stringify(hyperliquidTradesMessage()));
    });

    const report = await runWsLiveSmoke({
      venues: ["hyperliquid"],
      symbols: ["BTC"],
      maxMessages: 3,
      maxRuntimeMs: 1_000,
      closeGraceMs: 0,
      socketFactory: factory,
      restFetcher: fakeBinanceRestFetcher,
      now: fixedNow()
    });

    expect(sockets[0]?.sent.length).toBeGreaterThanOrEqual(2);
    expect(report.venues[0]).toMatchObject({
      exchange: "hyperliquid",
      messagesReceived: 3,
      subscribeAcks: 1,
      bookMessagesNormalized: 1,
      tradeMessagesNormalized: 1,
      normalizationErrors: 0
    });
  });

  it("consumes fake OKX messages and produces normalized book and trade counts", async () => {
    const { factory, sockets } = fakeSocketFactory((socket) => {
      socket.emit("open");
      socket.emit("message", JSON.stringify(okxSubscribeAck()));
      socket.emit("message", JSON.stringify(okxBookMessage()));
      socket.emit("message", JSON.stringify(okxTradeMessage()));
    });

    const report = await runWsLiveSmoke({
      venues: ["okx"],
      symbols: ["BTC"],
      maxMessages: 3,
      maxRuntimeMs: 1_000,
      closeGraceMs: 0,
      socketFactory: factory,
      now: fixedNow()
    });

    expect(sockets[0]?.url).toBe("wss://ws.okx.com:8443/ws/v5/public");
    expect(sockets[0]?.sent.length).toBe(3);
    expect(report.venues[0]).toMatchObject({
      exchange: "okx",
      messagesReceived: 3,
      subscribeAcks: 1,
      bookMessagesNormalized: 1,
      tradeMessagesNormalized: 1,
      normalizationErrors: 0
    });
  });

  it("consumes fake Bybit messages and produces normalized book and trade counts", async () => {
    const { factory, sockets } = fakeSocketFactory((socket) => {
      socket.emit("open");
      socket.emit("message", JSON.stringify(bybitSubscribeAck()));
      socket.emit("message", JSON.stringify(bybitBookMessage()));
      socket.emit("message", JSON.stringify(bybitTradeMessage()));
    });

    const report = await runWsLiveSmoke({
      venues: ["bybit"],
      symbols: ["BTC"],
      maxMessages: 3,
      maxRuntimeMs: 1_000,
      closeGraceMs: 0,
      socketFactory: factory,
      now: fixedNow()
    });

    expect(sockets[0]?.url).toBe("wss://stream.bybit.com/v5/public/linear");
    expect(sockets[0]?.sent.length).toBe(3);
    expect(report.venues[0]).toMatchObject({
      exchange: "bybit",
      messagesReceived: 3,
      subscribeAcks: 1,
      bookMessagesNormalized: 1,
      tradeMessagesNormalized: 1,
      normalizationErrors: 0
    });
  });
  it("consumes fake Bitget messages and produces normalized book and trade counts", async () => {
    const { factory, sockets } = fakeSocketFactory((socket) => {
      socket.emit("open");
      socket.emit("message", JSON.stringify(bitgetSubscribeAck()));
      socket.emit("message", JSON.stringify(bitgetBookMessage()));
      socket.emit("message", JSON.stringify(bitgetTradeMessage()));
    });

    const report = await runWsLiveSmoke({
      venues: ["bitget"],
      symbols: ["BTC"],
      maxMessages: 3,
      maxRuntimeMs: 1_000,
      closeGraceMs: 0,
      socketFactory: factory,
      now: fixedNow()
    });

    expect(sockets[0]?.url).toBe("wss://ws.bitget.com/v2/ws/public");
    expect(sockets[0]?.sent.length).toBe(3);
    expect(report.venues[0]).toMatchObject({
      exchange: "bitget",
      messagesReceived: 3,
      subscribeAcks: 1,
      bookMessagesNormalized: 1,
      tradeMessagesNormalized: 1,
      normalizationErrors: 0
    });
  });

  it("consumes fake Deribit messages and produces normalized book and trade counts", async () => {
    const { factory, sockets } = fakeSocketFactory((socket) => {
      socket.emit("open");
      socket.emit("message", JSON.stringify(deribitSubscribeAck()));
      socket.emit("message", JSON.stringify(deribitBookMessage()));
      socket.emit("message", JSON.stringify(deribitTradeMessage()));
    });

    const report = await runWsLiveSmoke({
      venues: ["deribit"],
      symbols: ["BTC"],
      maxMessages: 3,
      maxRuntimeMs: 1_000,
      closeGraceMs: 0,
      socketFactory: factory,
      now: fixedNow()
    });

    expect(sockets[0]?.url).toBe("wss://www.deribit.com/ws/api/v2");
    expect(sockets[0]?.sent.length).toBe(4);
    expect(report.venues[0]).toMatchObject({
      exchange: "deribit",
      messagesReceived: 3,
      subscribeAcks: 1,
      subscriptionChannelsSent: ["book.BTC-PERPETUAL.100ms", "ticker.BTC-PERPETUAL.100ms", "trades.BTC-PERPETUAL.100ms"],
      subscriptionChannelsAcknowledged: ["book.BTC-PERPETUAL.100ms"],
      subscriptionErrors: 0,
      transportInterruptions: 0,
      bookMessagesNormalized: 1,
      tradeMessagesNormalized: 1,
      normalizationErrors: 0
    });
    expect(report.venues[0]?.finalBookQuality[0]?.symbol).toBe("BTCUSDT");
  });

  it("sends Deribit set_heartbeat once after unchanged BTC/ETH subscriptions and correlates its ACK", async () => {
    vi.useFakeTimers();
    const controller = new AbortController();
    const diagnostics: Record<string, unknown>[] = [];
    const { factory, sockets } = fakeSocketFactory(() => undefined);
    const done = runWsLiveSmoke({
      venues: ["deribit"], symbols: ["BTC", "ETH"], tradeOnly: true,
      maxRuntimeMs: 180_000, operationalSession: true, closeGraceMs: 0, socketFactory: factory,
      signal: controller.signal, now: Date.now, diagnosticSink: (event) => diagnostics.push(event)
    });
    await vi.advanceTimersByTimeAsync(10_000);
    expect(sockets[0]?.sent).toEqual([]);

    sockets[0]?.emit("open");
    expect(sockets[0]?.sent).toEqual([
      '{"jsonrpc":"2.0","id":"deribit-BTCUSDT-trades","method":"public/subscribe","params":{"channels":["trades.BTC-PERPETUAL.100ms"]}}',
      '{"jsonrpc":"2.0","id":"deribit-ETHUSDT-trades","method":"public/subscribe","params":{"channels":["trades.ETH-PERPETUAL.100ms"]}}',
      '{"jsonrpc":"2.0","id":"deribit-session-set-heartbeat","method":"public/set_heartbeat","params":{"interval":60}}'
    ]);
    sockets[0]?.emit("message", JSON.stringify({ jsonrpc: "2.0", id: "deribit-session-set-heartbeat", result: "ok" }));
    for (let i = 0; i < 4; i++) {
      await vi.advanceTimersByTimeAsync(30_000);
      sockets[0]?.emit("pong");
    }
    expect(sockets[0]?.sent).toHaveLength(3);
    expect(diagnostics.filter((event) => event.event_type === "DERIBIT_HEARTBEAT_CONFIG_SENT")).toHaveLength(1);
    expect(diagnostics.filter((event) => event.event_type === "DERIBIT_HEARTBEAT_CONFIGURED")).toEqual([
      expect.objectContaining({ request_id: "deribit-session-set-heartbeat", result: "ok", interval_seconds: 60 })
    ]);
    controller.abort();
    await vi.runAllTimersAsync();
    await done;
  });

  it("does not enable the generic heartbeat for OKX", async () => {
    vi.useFakeTimers();
    const controller = new AbortController();
    const { factory, sockets } = fakeSocketFactory((socket) => socket.emit("open"));
    const done = runWsLiveSmoke({
      venues: ["okx"], symbols: ["BTC"], tradeOnly: true,
      maxRuntimeMs: 120_000, closeGraceMs: 0, socketFactory: factory,
      signal: controller.signal, now: Date.now
    });
    await vi.advanceTimersByTimeAsync(60_000);
    expect(sockets[0]?.sent).toHaveLength(1);
    controller.abort();
    await vi.runAllTimersAsync();
    await done;
  });

  it("keeps Bitget's existing generic heartbeat unchanged", async () => {
    vi.useFakeTimers();
    const controller = new AbortController();
    const { factory, sockets } = fakeSocketFactory((socket) => socket.emit("open"));
    const done = runWsLiveSmoke({
      venues: ["bitget"], symbols: ["BTC"], tradeOnly: true,
      maxRuntimeMs: 120_000, closeGraceMs: 0, socketFactory: factory,
      signal: controller.signal, now: Date.now
    });
    await vi.advanceTimersByTimeAsync(30_000);
    expect(sockets[0]?.sent.at(-1)).toBe("ping");
    controller.abort();
    await vi.runAllTimersAsync();
    await done;
  });

  it("keeps Deribit heartbeat protocol traffic non-factual and responds once to every test_request", async () => {
    const diagnostics: Record<string, unknown>[] = [];
    const normalizedTrades: unknown[] = [];
    const { factory, sockets } = fakeSocketFactory((socket) => {
      socket.emit("open");
      socket.emit("message", JSON.stringify({ jsonrpc: "2.0", id: "deribit-session-set-heartbeat", result: "ok" }));
      socket.emit("message", JSON.stringify({ jsonrpc: "2.0", method: "heartbeat", params: { type: "heartbeat" } }));
      expect(socket.sent).toHaveLength(2);
      socket.emit("message", JSON.stringify({ jsonrpc: "2.0", method: "heartbeat", params: { type: "test_request" } }));
      socket.emit("message", JSON.stringify({ jsonrpc: "2.0", id: "deribit-session-test-1", result: { version: "1.2.3" } }));
      socket.emit("message", JSON.stringify({ jsonrpc: "2.0", method: "heartbeat", params: { type: "test_request" } }));
      socket.emit("message", JSON.stringify(deribitTradeFor("BTC", 10)));
      socket.emit("close", 1000, "test");
    });
    const report = await runWsLiveSmoke({
      venues: ["deribit"], symbols: ["BTC"], tradeOnly: true,
      maxRuntimeMs: 1_000, closeGraceMs: 0, socketFactory: factory, now: fixedNow(),
      diagnosticSink: (event) => diagnostics.push(event),
      normalizedTradeSink: (event) => normalizedTrades.push(event)
    });

    expect(sockets[0]?.sent.slice(2)).toEqual([
      '{"jsonrpc":"2.0","id":"deribit-session-test-1","method":"public/test","params":{}}',
      '{"jsonrpc":"2.0","id":"deribit-session-test-2","method":"public/test","params":{}}'
    ]);
    expect(new Set(sockets[0]?.sent.map((payload) => JSON.parse(payload).id)).size).toBe(4);
    expect(report.venues[0]?.tradeMessagesNormalized).toBe(1);
    expect(normalizedTrades).toHaveLength(1);
    expect(diagnostics.filter((event) => event.event_type === "DERIBIT_TEST_REQUEST")).toHaveLength(2);
    expect(diagnostics.filter((event) => event.event_type === "DERIBIT_TEST_RESPONSE_SENT")).toHaveLength(2);
    expect(diagnostics.filter((event) => event.event_type === "WS_FIRST_FACT")).toHaveLength(1);
    expect(diagnostics.find((event) => event.event_type === "WS_CLOSE")?.protocol).toEqual({
      heartbeat_count: 3,
      test_request_count: 2,
      test_responses_sent: 2,
      last_server_heartbeat_at: expect.any(String),
      last_test_request_at: expect.any(String),
      last_test_response_at: expect.any(String)
    });
  });

  it("records an explicit Deribit set_heartbeat error without treating it as a subscription error", async () => {
    const diagnostics: Record<string, unknown>[] = [];
    const { factory } = fakeSocketFactory((socket) => {
      socket.emit("open");
      socket.emit("message", JSON.stringify({ jsonrpc: "2.0", id: "deribit-session-set-heartbeat", error: { code: 11050, message: "bad interval" } }));
      socket.emit("close", 1000, "test");
    });
    const report = await runWsLiveSmoke({
      venues: ["deribit"], symbols: ["BTC"], tradeOnly: true,
      maxRuntimeMs: 1_000, closeGraceMs: 0, socketFactory: factory, now: fixedNow(),
      diagnosticSink: (event) => diagnostics.push(event)
    });

    expect(report.venues[0]?.subscriptionErrors).toBe(0);
    expect(diagnostics.find((event) => event.event_type === "DERIBIT_HEARTBEAT_CONFIG_ERROR")).toMatchObject({
      request_id: "deribit-session-set-heartbeat", error_code: 11050, error_message: "bad interval"
    });
  });

  for (const termination of ["close", "error", "abort", "max-runtime"] as const) {
    it(`does not answer Deribit test_request after ${termination}`, async () => {
      vi.useFakeTimers();
      const controller = new AbortController();
      const { factory, sockets } = fakeSocketFactory((socket) => socket.emit("open"));
      const done = runWsLiveSmoke({
        venues: ["deribit"], symbols: ["BTC"], tradeOnly: true,
        maxRuntimeMs: 1_000, closeGraceMs: 0, socketFactory: factory,
        signal: controller.signal, now: Date.now
      });
      await Promise.resolve();
      const sentBeforeTermination = sockets[0]!.sent.length;
      if (termination === "close") sockets[0]!.emit("close", 1000, "test");
      if (termination === "error") sockets[0]!.emit("error", new Error("test"));
      if (termination === "abort") controller.abort();
      if (termination === "max-runtime") await vi.advanceTimersByTimeAsync(1_000);
      sockets[0]!.emit("message", JSON.stringify({ jsonrpc: "2.0", method: "heartbeat", params: { type: "test_request" } }));
      expect(sockets[0]?.sent).toHaveLength(sentBeforeTermination);
      await vi.runAllTimersAsync();
      await done;
    });
  }

  it("closes fake sockets on max message count", async () => {
    const { factory, sockets } = fakeSocketFactory((socket) => {
      socket.emit("open");
      socket.emit("message", JSON.stringify(binanceDepthMessage()));
    });

    await runWsLiveSmoke({
      venues: ["binance"],
      symbols: ["BTC"],
      maxMessages: 1,
      maxRuntimeMs: 1_000,
      closeGraceMs: 0,
      socketFactory: factory,
      restFetcher: fakeBinanceRestFetcher,
      now: fixedNow()
    });

    expect(sockets[0]?.closeCalls).toBe(1);
  });

  it("closes OKX, Bybit, Bitget, and Deribit fake sockets on max message count", async () => {
    for (const venue of ["okx", "bybit", "bitget", "deribit"] as const) {
      const { factory, sockets } = fakeSocketFactory((socket) => {
        socket.emit("open");
        socket.emit("message", JSON.stringify(bookMessageForVenue(venue)));
      });

      await runWsLiveSmoke({
        venues: [venue],
        symbols: ["BTC"],
        maxMessages: 1,
        maxRuntimeMs: 1_000,
        closeGraceMs: 0,
        socketFactory: factory,
        now: fixedNow()
      });

      expect(sockets[0]?.closeCalls).toBe(1);
    }
  });

  it("increments failed Binance normalization and does not persist raw payload content", async () => {
    const { factory } = fakeSocketFactory((socket) => {
      socket.emit("open");
      socket.emit(
        "message",
        JSON.stringify({
          stream: "btcusdt@aggTrade",
          data: {
            e: "aggTrade",
            E: Date.parse("2026-06-28T12:00:00.100Z"),
            s: "BTCUSDT",
            a: 12345,
            p: "NaN",
            q: "0.15",
            T: Date.parse("2026-06-28T12:00:00.100Z"),
            m: false,
            rawPayloadSentinel: "RAW_PAYLOAD_MARKER"
          }
        })
      );
    });

    const report = await runWsLiveSmoke({
      venues: ["binance"],
      symbols: ["BTC"],
      tradeOnly: true,
      maxMessages: 1,
      maxRuntimeMs: 1_000,
      closeGraceMs: 0,
      socketFactory: factory,
      restFetcher: fakeBinanceRestFetcher,
      now: fixedNow()
    });

    expect(report.venues[0]?.normalizationErrors).toBe(1);
    expect(JSON.stringify(report)).not.toContain("RAW_PAYLOAD_MARKER");
  });

  it("increments failed OKX, Bybit, Bitget, and Deribit normalization without persisting raw payload content", async () => {
    for (const venue of ["okx", "bybit", "bitget", "deribit"] as const) {
      const { factory } = fakeSocketFactory((socket) => {
        socket.emit("open");
        socket.emit("message", JSON.stringify(invalidTradeMessageForVenue(venue)));
      });

      const report = await runWsLiveSmoke({
        venues: [venue],
        symbols: ["BTC"],
        maxMessages: 1,
        maxRuntimeMs: 1_000,
        closeGraceMs: 0,
        socketFactory: factory,
        now: fixedNow()
      });

      expect(report.venues[0]?.normalizationErrors).toBe(1);
      expect(JSON.stringify(report)).not.toContain("RAW_PAYLOAD_MARKER");
    }
  });

  it("renders OKX, Bybit, Bitget, and Deribit report rows without raw payload fields", async () => {
    const { factory } = fakeSocketFactory((socket) => {
      socket.emit("open");
      socket.emit("message", JSON.stringify(bookMessageForVenue(socket.venue as "okx" | "bybit" | "bitget" | "deribit")));
    });

    const report = await runWsLiveSmoke({
      venues: ["okx", "bybit", "bitget", "deribit"],
      symbols: ["BTC"],
      maxMessages: 4,
      maxRuntimeMs: 1_000,
      closeGraceMs: 0,
      socketFactory: factory,
      now: fixedNow()
    });
    const markdown = renderWsLiveSmokeMarkdown(report);

    expect(markdown).toContain("| okx | yes | 1 | 1 | 0 |");
    expect(markdown).toContain("| bybit | yes | 1 | 1 | 0 |");
    expect(markdown).toContain("| bitget | yes | 1 | 1 | 0 |");
    expect(markdown).toContain("| deribit | yes | 1 | 1 | 0 |");
    expect(markdown).not.toMatch(/rawPayload|rawFrame|rawMessage|RAW_PAYLOAD_MARKER/);
  });

  it("emits normalized trade sink events for all six public venues", async () => {
    for (const venue of ["binance", "hyperliquid", "okx", "bybit", "bitget", "deribit"] as const) {
      const emitted: string[] = [];
      const { factory } = fakeSocketFactory((socket) => {
        socket.emit("open");
        socket.emit("message", JSON.stringify(tradeMessageForVenue(venue)));
      });
      await runWsLiveSmoke({
        venues: [venue],
        symbols: ["BTC"],
        tradeOnly: true,
        maxMessages: 1,
        maxRuntimeMs: 1_000,
        closeGraceMs: 0,
        socketFactory: factory,
        restFetcher: fakeBinanceRestFetcher,
        now: fixedNow(),
        normalizedTradeSink: ({ event }) => emitted.push(`${event.exchange}:${event.tradeId}`)
      });
      expect(emitted).toEqual([`${venue}:${venue === "hyperliquid" ? "12345" : "1"}`]);
    }
  });

  it("emits one correlated lifecycle with two Deribit ACKs, first fact once per lane, error detail, and bounded close state", async () => {
    const diagnostics: Record<string, unknown>[] = [];
    const { factory, sockets } = fakeSocketFactory((socket) => {
      socket.emit("open");
      socket.emit("message", JSON.stringify(deribitTradeSubscribeAck("BTCUSDT", "BTC-PERPETUAL")));
      socket.emit("message", JSON.stringify(deribitTradeSubscribeAck("ETHUSDT", "ETH-PERPETUAL")));
      for (let index = 0; index < 100; index += 1) {
        socket.emit("message", JSON.stringify(deribitTradeFor(index === 1 ? "ETH" : "BTC", index + 1)));
      }
      socket.emit("error", Object.assign(new Error("fake reset"), { code: "ECONNRESET" }));
    });

    await runWsLiveSmoke({
      venues: ["deribit"], symbols: ["BTC", "ETH"], tradeOnly: true, maxMessages: 1_000,
      maxRuntimeMs: 1_000, closeGraceMs: 0, socketFactory: factory, now: fixedNow(),
      attempt: 7, diagnosticSink: (event) => diagnostics.push(event)
    });

    expect(sockets[0]?.sent).toHaveLength(3);
    expect(diagnostics.filter((event) => event.event_type === "WS_SUBSCRIBE_SENT")).toHaveLength(2);
    expect(diagnostics.filter((event) => event.event_type === "WS_SUBSCRIBE_ACK")).toHaveLength(2);
    expect(diagnostics.filter((event) => event.event_type === "WS_FIRST_FACT")).toHaveLength(2);
    expect(diagnostics.find((event) => event.event_type === "WS_CONNECT_ATTEMPT")).toMatchObject({ attempt: 7, ack_supported: true });
    expect(diagnostics.find((event) => event.event_type === "WS_ERROR")).toMatchObject({ error_code: "ECONNRESET", error_message: "fake reset" });
    expect(diagnostics.find((event) => event.event_type === "WS_CLOSE")).toMatchObject({ close_code: 1000, was_clean: null, direct_reason: "connection_error" });
    expect(diagnostics.find((event) => event.event_type === "WS_CLOSE")?.last_facts).toHaveLength(2);
    expect(new Set(diagnostics.map((event) => event.cycle_id)).size).toBe(1);
  });

  it("records a Deribit close before full ACK without manufacturing the missing ACK", async () => {
    const diagnostics: Record<string, unknown>[] = [];
    const { factory } = fakeSocketFactory((socket) => {
      socket.emit("open");
      socket.emit("message", JSON.stringify(deribitTradeSubscribeAck("BTCUSDT", "BTC-PERPETUAL")));
      socket.emit("close", 4001, Buffer.from("test close"));
    });

    await runWsLiveSmoke({
      venues: ["deribit"], symbols: ["BTC", "ETH"], tradeOnly: true,
      maxRuntimeMs: 1_000, closeGraceMs: 0, socketFactory: factory, now: fixedNow(),
      diagnosticSink: (event) => diagnostics.push(event)
    });

    expect(diagnostics.filter((event) => event.event_type === "WS_SUBSCRIBE_SENT")).toHaveLength(2);
    expect(diagnostics.filter((event) => event.event_type === "WS_SUBSCRIBE_ACK")).toHaveLength(1);
    expect(diagnostics.find((event) => event.event_type === "WS_CLOSE")).toMatchObject({ close_code: 4001, close_reason: "test close", direct_reason: null });
  });

  it("maps non-Deribit explicit subscription ACK and error messages to the same schema", async () => {
    const diagnostics: Record<string, unknown>[] = [];
    const { factory } = fakeSocketFactory((socket) => {
      socket.emit("open");
      socket.emit("message", JSON.stringify(okxSubscribeAck()));
      socket.emit("message", JSON.stringify({ event: "error", code: "60012", msg: "bad request", arg: { channel: "trades", instId: "BTC-USDT-SWAP" } }));
      socket.emit("close", 1000, "test");
    });

    await runWsLiveSmoke({
      venues: ["okx"], symbols: ["BTC"], tradeOnly: true,
      maxRuntimeMs: 1_000, closeGraceMs: 0, socketFactory: factory, now: fixedNow(),
      diagnosticSink: (event) => diagnostics.push(event)
    });

    expect(diagnostics.find((event) => event.event_type === "WS_SUBSCRIBE_ACK")).toMatchObject({ venue: "okx", success: true });
    expect(diagnostics.find((event) => event.event_type === "WS_SUBSCRIBE_ERROR")).toMatchObject({ venue: "okx", success: false, error_code: "60012", error_message: "bad request" });
  });
});

describe("ws live smoke report renderer", () => {
  it("includes the diagnostic warning and excludes raw payload fields", async () => {
    const report = await sampleReport();
    const markdown = renderWsLiveSmokeMarkdown(report);

    expect(markdown).toContain("not a venue promotion");
    expect(markdown).not.toMatch(/rawPayload|rawFrame|rawMessage|RAW_PAYLOAD_MARKER/);
  });
});

function fakeSocketFactory(schedule: (socket: FakeSocket) => void): { factory: WebSocketFactory; sockets: FakeSocket[] } {
  const sockets: FakeSocket[] = [];
  return {
    sockets,
    factory: (url, venue) => {
      const socket = new FakeSocket(url, venue);
      sockets.push(socket);
      queueMicrotask(() => schedule(socket));
      return socket;
    }
  };
}

function fixedNow() {
  let tick = 0;
  const base = Date.parse("2026-06-28T12:00:00.000Z");
  return () => base + tick++ * 100;
}

async function sampleReport(): Promise<WsLiveSmokeReport> {
  const { factory } = fakeSocketFactory((socket) => {
    socket.emit("open");
    socket.emit("message", JSON.stringify(hyperliquidL2BookMessage()));
  });

  return runWsLiveSmoke({
    venues: ["hyperliquid"],
    symbols: ["BTC"],
    maxMessages: 1,
    maxRuntimeMs: 1_000,
    closeGraceMs: 0,
    socketFactory: factory,
    now: fixedNow()
  });
}

function fakeBinanceRestFetcher(): Promise<unknown> {
  return Promise.resolve({
    lastUpdateId: 100,
    bids: [["49999.00", "1"]],
    asks: [["50002.00", "1"]]
  });
}


function bookMessageForVenue(venue: "okx" | "bybit" | "bitget" | "deribit") {
  if (venue === "okx") return okxBookMessage();
  if (venue === "bybit") return bybitBookMessage();
  if (venue === "bitget") return bitgetBookMessage();
  return deribitBookMessage();
}

function tradeMessageForVenue(venue: WsLiveSmokeVenue) {
  if (venue === "binance") return { ...binanceTradeMessage(), data: { ...binanceTradeMessage().data, a: 1 } };
  if (venue === "hyperliquid") return hyperliquidTradesMessage();
  if (venue === "okx") return okxTradeMessage();
  if (venue === "bybit") return bybitTradeMessage();
  if (venue === "bitget") return bitgetTradeMessage();
  return deribitTradeMessage();
}

function invalidTradeMessageForVenue(venue: "okx" | "bybit" | "bitget" | "deribit") {
  if (venue === "okx") return invalidOkxTradeMessage();
  if (venue === "bybit") return invalidBybitTradeMessage();
  if (venue === "bitget") return invalidBitgetTradeMessage();
  return invalidDeribitTradeMessage();
}
function binanceDepthMessage() {
  return {
    stream: "btcusdt@depth@100ms",
    data: {
      e: "depthUpdate",
      E: Date.parse("2026-06-28T12:00:00.100Z"),
      T: Date.parse("2026-06-28T12:00:00.100Z"),
      s: "BTCUSDT",
      U: 101,
      u: 105,
      pu: 100,
      b: [["50000.00", "1.25"]],
      a: [["50001.00", "0.75"]]
    }
  };
}

function binanceTradeMessage() {
  return {
    stream: "btcusdt@aggTrade",
    data: {
      e: "aggTrade",
      E: Date.parse("2026-06-28T12:00:00.100Z"),
      s: "BTCUSDT",
      a: 12345,
      p: "50000.50",
      q: "0.15",
      T: Date.parse("2026-06-28T12:00:00.100Z"),
      m: false
    }
  };
}

function hyperliquidL2BookMessage() {
  return {
    channel: "l2Book",
    data: {
      coin: "BTC",
      time: 1_782_645_600_000,
      levels: [
        [{ px: "50000.00", sz: "1.25", n: 2 }],
        [{ px: "50001.00", sz: "0.75", n: 1 }]
      ]
    }
  };
}

function hyperliquidTradesMessage() {
  return {
    channel: "trades",
    data: [{ coin: "BTC", side: "B", px: "50000.50", sz: "0.15", time: 1_782_645_599_900, tid: 12345 }]
  };
}

function okxSubscribeAck() {
  return { event: "subscribe", arg: { channel: "books", instId: "BTC-USDT-SWAP" } };
}

function okxBookMessage() {
  return {
    arg: { channel: "books", instId: "BTC-USDT-SWAP" },
    action: "snapshot",
    data: [
      {
        instId: "BTC-USDT-SWAP",
        ts: 1_782_645_600_000,
        seqId: "101",
        prevSeqId: "100",
        checksum: "123456",
        bids: [["50000.00", "1.25", "0", "2"]],
        asks: [["50001.00", "0.75", "0", "1"]]
      }
    ]
  };
}

function okxTradeMessage() {
  return {
    arg: { channel: "trades", instId: "BTC-USDT-SWAP" },
    data: [{ instId: "BTC-USDT-SWAP", tradeId: "1", px: "50000.50", sz: "0.15", side: "buy", ts: 1_782_645_599_900 }]
  };
}

function invalidOkxTradeMessage() {
  return {
    arg: { channel: "trades", instId: "BTC-USDT-SWAP" },
    data: [{ instId: "BTC-USDT-SWAP", tradeId: "1", px: "NaN", sz: "0.15", side: "buy", ts: 1_782_645_599_900, rawPayloadSentinel: "RAW_PAYLOAD_MARKER" }]
  };
}

function bybitSubscribeAck() {
  return { op: "subscribe", success: true, ret_msg: "", conn_id: "abc" };
}

function bybitBookMessage() {
  return {
    topic: "orderbook.50.BTCUSDT",
    type: "snapshot",
    ts: 1_782_645_600_000,
    data: {
      s: "BTCUSDT",
      b: [["50000.00", "1.25"]],
      a: [["50001.00", "0.75"]],
      u: 12345,
      seq: 10_001,
      cts: 1_782_645_599_900
    }
  };
}

function bybitTradeMessage() {
  return {
    topic: "publicTrade.BTCUSDT",
    type: "snapshot",
    ts: 1_782_645_600_000,
    data: [{ T: 1_782_645_599_900, s: "BTCUSDT", S: "Buy", v: "0.15", p: "50000.50", i: "1", BT: false }]
  };
}

function invalidBybitTradeMessage() {
  return {
    topic: "publicTrade.BTCUSDT",
    type: "snapshot",
    ts: 1_782_645_600_000,
    data: [{ T: 1_782_645_599_900, s: "BTCUSDT", S: "Buy", v: "0.15", p: "NaN", i: "1", rawPayloadSentinel: "RAW_PAYLOAD_MARKER" }]
  };
}
function bitgetSubscribeAck() {
  return { event: "subscribe", arg: { instType: "USDT-FUTURES", channel: "books", instId: "BTCUSDT" } };
}

function bitgetBookMessage() {
  return {
    action: "snapshot",
    arg: { instType: "USDT-FUTURES", channel: "books", instId: "BTCUSDT" },
    data: [
      {
        instId: "BTCUSDT",
        ts: 1_782_645_600_000,
        seq: "101",
        checksum: "123456",
        bids: [["50000.00", "1.25"]],
        asks: [["50001.00", "0.75"]]
      }
    ]
  };
}

function bitgetTradeMessage() {
  return {
    action: "snapshot",
    arg: { instType: "USDT-FUTURES", channel: "trade", instId: "BTCUSDT" },
    data: [{ instId: "BTCUSDT", tradeId: "1", price: "50000.50", size: "0.15", side: "buy", ts: 1_782_645_599_900 }]
  };
}

function invalidBitgetTradeMessage() {
  return {
    action: "snapshot",
    arg: { instType: "USDT-FUTURES", channel: "trade", instId: "BTCUSDT" },
    data: [{ instId: "BTCUSDT", tradeId: "1", price: "NaN", size: "0.15", side: "buy", ts: 1_782_645_599_900, rawPayloadSentinel: "RAW_PAYLOAD_MARKER" }]
  };
}

function deribitSubscribeAck() {
  return { jsonrpc: "2.0", id: "deribit-BTCUSDT-book", result: ["book.BTC-PERPETUAL.100ms"] };
}

function deribitTradeSubscribeAck(symbol: string, instrument: string) {
  return { jsonrpc: "2.0", id: `deribit-${symbol}-trades`, result: [`trades.${instrument}.100ms`] };
}

function deribitTradeFor(symbol: "BTC" | "ETH", tradeSeq: number) {
  const instrument = `${symbol}-PERPETUAL`;
  return {
    jsonrpc: "2.0",
    method: "subscription",
    params: {
      channel: `trades.${instrument}.100ms`,
      data: [{ timestamp: 1_782_645_599_900 + tradeSeq, instrument_name: instrument, trade_id: `${symbol}-${tradeSeq}`, trade_seq: tradeSeq, direction: "buy", price: "50000.50", amount: "0.15" }]
    }
  };
}

function deribitBookMessage() {
  return {
    jsonrpc: "2.0",
    method: "subscription",
    params: {
      channel: "book.BTC-PERPETUAL.100ms",
      data: {
        timestamp: 1_782_645_600_000,
        instrument_name: "BTC-PERPETUAL",
        change_id: 100,
        bids: [["new", "50000.00", "1.25"]],
        asks: [["50001.00", "0.75"]]
      }
    }
  };
}

function deribitTradeMessage() {
  return {
    jsonrpc: "2.0",
    method: "subscription",
    params: {
      channel: "trades.BTC-PERPETUAL.100ms",
      data: [{ timestamp: 1_782_645_599_900, instrument_name: "BTC-PERPETUAL", trade_id: "1", trade_seq: 10, direction: "buy", price: "50000.50", amount: "0.15" }]
    }
  };
}

function invalidDeribitTradeMessage() {
  return {
    jsonrpc: "2.0",
    method: "subscription",
    params: {
      channel: "trades.BTC-PERPETUAL.100ms",
      data: [
        {
          timestamp: 1_782_645_599_900,
          instrument_name: "BTC-PERPETUAL",
          trade_id: "1",
          trade_seq: 10,
          direction: "buy",
          price: "NaN",
          amount: "0.15",
          rawPayloadSentinel: "RAW_PAYLOAD_MARKER"
        }
      ]
    }
  };
}

describe("absolute Canary cutoff", () => {
  afterEach(() => vi.useRealTimers());
  it.each([0,1499,5000])("uses remaining time after %s ms startup",async startup => {
    vi.useFakeTimers();vi.setSystemTime(10000+startup);
    const {factory}=fakeSocketFactory(socket=>socket.emit("open"));
    const done=runWsLiveSmoke({venues:["binance"],symbols:["BTC"],tradeOnly:true,operationalSession:true,
      maxRuntimeMs:120000,captureDeadlineMs:130000,closeGraceMs:0,socketFactory:factory});
    await vi.advanceTimersByTimeAsync(120000-startup-1);
    let finished=false;void done.then(()=>{finished=true;});await Promise.resolve();
    expect(finished).toBe(false);
    await vi.advanceTimersByTimeAsync(2);
    const report=await done;
    expect(report.stopReason).toBe("max_runtime_reached");
    expect(Date.parse(report.finishedAt)).toBeGreaterThanOrEqual(130000);
    expect(report.durationMs).toBeLessThanOrEqual(120000-startup+1);
  });
  it.each(["planned","early","operator"])("preserves %s cutoff authority",async mode => {
    vi.useFakeTimers();vi.setSystemTime(10000);
    const planned=new AbortController(),operator=new AbortController();
    const {factory}=fakeSocketFactory(socket=>socket.emit("open"));
    const done=runWsLiveSmoke({venues:["binance"],symbols:["BTC"],tradeOnly:true,operationalSession:true,
      maxRuntimeMs:120000,captureDeadlineMs:130000,deadlineSignal:planned.signal,signal:operator.signal,
      closeGraceMs:0,socketFactory:factory});
    // Move wall time without firing the local timer: exercise the independent notification.
    vi.setSystemTime(mode==="early"?129999:130000);
    if(mode==="operator")operator.abort();else planned.abort();
    await vi.advanceTimersByTimeAsync(1);
    expect((await done).stopReason).toBe(mode==="planned"?"max_runtime_reached":"user_interrupt");
  });
});

it("continuous producer survives a logical runtime boundary and renewal without a second socket", async()=>{
  const lease=await import("../continuous-deadline");
  vi.useFakeTimers();vi.setSystemTime(0);
  let cutoff=2000;
  const spy=vi.spyOn(lease,"continuousDeadline").mockReturnValue(()=>cutoff);
  const sockets:FakeSocket[]=[];
  const factory:WebSocketFactory=(url)=>{const socket=new FakeSocket(url,"binance");sockets.push(socket);queueMicrotask(()=>socket.emit("open"));return socket;};
  try {
    const done=runWsLiveSmoke({venues:["binance"],symbols:["BTC"],tradeOnly:true,operationalSession:true,
      maxRuntimeMs:1000,closeGraceMs:0,socketFactory:factory,sourceSilenceMs:{binance:60000}});
    await vi.advanceTimersByTimeAsync(1100);
    expect(sockets).toHaveLength(1);expect(sockets[0]!.closeCalls).toBe(0);
    cutoff=4000;
    await vi.advanceTimersByTimeAsync(2000);
    expect(sockets).toHaveLength(1);expect(sockets[0]!.closeCalls).toBe(0);
    await vi.advanceTimersByTimeAsync(1000);
    expect((await done).stopReason).toBe("max_runtime_reached");
    expect(sockets).toHaveLength(1);expect(sockets[0]!.closeCalls).toBeGreaterThan(0);
  } finally {spy.mockRestore();vi.useRealTimers();}
});

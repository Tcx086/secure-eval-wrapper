import { describe, expect, it } from "vitest";
import { renderWsLiveSmokeMarkdown } from "./live-smoke-report";
import type { WsLiveSmokeReport } from "./live-smoke-runner";

describe("WebSocket live smoke report renderer", () => {
  it("renders Binance bootstrap evidence with summary columns aligned to the header", () => {
    const report = sampleReport() as WsLiveSmokeReport & { rawRestPayload?: string };
    report.rawRestPayload = "RAW_REST_PAYLOAD_MARKER";
    const markdown = renderWsLiveSmokeMarkdown(report);
    const lines = markdown.split("\n");
    const header = lines.find((line) => line.startsWith("| Venue |"));
    const row = lines.find((line) => line.startsWith("| binance |"));

    expect(header).toBeDefined();
    expect(row).toBeDefined();
    expect(columnCount(row ?? "")).toBe(columnCount(header ?? ""));
    expect(row).toContain("| 2/3 | 7 | 5 |");
    expect(markdown).toContain("- Buffered Binance deltas: 7");
    expect(markdown).toContain("- Aligned Binance deltas: 5");
    expect(markdown).toContain("- Dropped Binance deltas: 2");
    expect(markdown).toContain("- Bootstrap alignment failures: 1");
    expect(markdown).toContain("No raw WebSocket frames, raw REST payloads");
    expect(markdown).not.toMatch(/RAW_REST_PAYLOAD_MARKER|RAW_WEBSOCKET_FRAME_MARKER|rawPayload|rawFrame|rawMessage/);
  });
});

function columnCount(row: string) {
  return row.split("|").slice(1, -1).length;
}

function sampleReport(): WsLiveSmokeReport {
  const timestamp = "2026-06-28T12:00:00.000Z";

  return {
    startedAt: timestamp,
    finishedAt: "2026-06-28T12:00:01.000Z",
    durationMs: 1000,
    requestedVenues: ["binance"],
    requestedSymbols: ["BTC"],
    stopReason: "max_message_count_reached",
    guardrails: {
      confirmEnvRequired: "CONFIRM_WS_LIVE_SMOKE=YES",
      ciOverrideRequired: "ALLOW_WS_SMOKE_IN_CI=YES",
      defaultMaxRuntimeMs: 20_000,
      hardMaxRuntimeMs: 120_000,
      maxRuntimeMs: 20_000,
      maxMessages: 200,
      defaultSymbols: ["BTC", "ETH"],
      defaultVenues: ["binance", "hyperliquid", "okx", "bybit", "bitget", "deribit"],
      allowedVenues: ["binance", "hyperliquid", "okx", "bybit", "bitget", "deribit"],
      privateApis: false,
      accountStreams: false,
      restBootstrap: true,
      rawPayloadPersistence: false,
      longRunningCollector: false
    },
    venues: [
      {
        exchange: "binance",
        marketType: "perp",
        symbols: ["BTCUSDT"],
        connected: true,
        connectionErrors: [],
        subscribeAcks: 0,
        subscriptionChannelsSent: [],
        subscriptionChannelsAcknowledged: [],
        subscriptionErrors: 0,
        transportInterruptions: 0,
        messagesReceived: 12,
        bookMessagesNormalized: 9,
        tradeMessagesNormalized: 3,
        normalizationErrors: 0,
        sequenceGaps: 0,
        crossedBooks: 0,
        staleBooks: 0,
        reconnects: 0,
        restBootstrapRequests: 3,
        restBootstrapSucceeded: 2,
        restBootstrapFailed: 1,
        bootstrapBufferedDeltas: 7,
        bootstrapDroppedDeltas: 2,
        bootstrapAlignedDeltas: 5,
        bootstrapAlignmentFailures: 1,
        finalBookQuality: [
          {
            exchange: "binance",
            marketType: "perp",
            symbol: "BTCUSDT",
            timestamp,
            status: "healthy",
            bestBid: 50000,
            bestAsk: 50001,
            midPrice: 50000.5,
            spreadBps: 0.2,
            bidLevels: 10,
            askLevels: 10,
            sequence: 105,
            previousSequence: 100,
            checksum: null,
            checksumValid: null,
            sequenceGap: false,
            crossedBook: false,
            staleMs: 0,
            lastEventAt: timestamp,
            lastRestSnapshotAt: timestamp,
            lastRecoveryAt: null,
            recoveryCount: 0,
            droppedEventCount: 0,
            reasonCodes: [],
            notes: []
          }
        ],
        venueDataQuality: {
          exchange: "binance",
          marketType: "perp",
          timestamp,
          status: "healthy",
          source: "live",
          symbols: ["BTCUSDT"],
          websocketConnected: true,
          connectionState: "open",
          activeSubscriptions: 3,
          expectedSubscriptions: 3,
          lastHeartbeatAt: timestamp,
          heartbeatAgeMs: 0,
          latestBookAt: timestamp,
          latestTradeAt: timestamp,
          latestTickerAt: null,
          latestFundingAt: null,
          latestOpenInterestAt: null,
          reconnectCount: 0,
          restRecoveryCount: 0,
          rateLimited: false,
          missingFields: [],
          bookQuality: [],
          warnings: [],
          notes: []
        },
        notes: []
      }
    ]
  };
}

import { describe, expect, it } from "vitest";
import type { NormalizedBookEvent, NormalizedTradeEvent } from "@oml/shared";
import { replayVenueEvents } from "./replay-harness";

const eventTime = "2026-06-28T12:00:00.000Z";
const receivedAt = "2026-06-28T12:00:00.100Z";
const nowMs = Date.parse("2026-06-28T12:00:01.000Z");

function bookEvent(overrides: Partial<NormalizedBookEvent> = {}): NormalizedBookEvent {
  return {
    exchange: "binance",
    marketType: "perp",
    symbol: "BTCUSDT",
    venueSymbol: "BTCUSDT",
    source: "websocket",
    eventType: "snapshot",
    timestamp: eventTime,
    receivedAt,
    bids: [{ price: 100, size: 1 }],
    asks: [{ price: 101, size: 1 }],
    firstSequence: null,
    sequence: 100,
    previousSequence: null,
    checksum: null,
    rawChannel: "depth",
    isBootstrap: true,
    isRecovery: false,
    ...overrides
  };
}

function tradeEvent(overrides: Partial<NormalizedTradeEvent> = {}): NormalizedTradeEvent {
  return {
    exchange: "binance",
    marketType: "perp",
    symbol: "BTCUSDT",
    venueSymbol: "BTCUSDT",
    source: "websocket",
    timestamp: "2026-06-28T12:00:00.500Z",
    receivedAt: "2026-06-28T12:00:00.550Z",
    tradeId: "1",
    sequence: 1,
    side: "buy",
    price: 100.5,
    size: 0.25,
    rawChannel: "aggTrade",
    isLiquidation: false,
    isBlockTrade: false,
    ...overrides
  };
}

describe("WebSocket replay harness", () => {
  it("replays a healthy Binance snapshot and delta sequence", () => {
    const result = replayVenueEvents({
      bookEvents: [
        bookEvent(),
        bookEvent({
          eventType: "delta",
          bids: [{ price: 100.5, size: 2 }],
          asks: [{ price: 101.5, size: 3 }],
          firstSequence: 101,
          previousSequence: 100,
          sequence: 101,
          isBootstrap: false
        })
      ],
      tradeEvents: [tradeEvent()],
      activeSubscriptions: 2,
      expectedSubscriptions: 2,
      nowMs
    });

    expect(result.venueQuality.status).toBe("healthy");
    expect(result.bookReplay.finalBookQuality[0]?.status).toBe("healthy");
    expect(result.latestTradeAt).toBe("2026-06-28T12:00:00.500Z");
    expect(result.counts).toMatchObject({ bookEvents: 2, tradeEvents: 1, rejectedEvents: 0, sequenceGaps: 0 });
  });

  it("marks Binance sequence breaks as recovering with sequence_gap", () => {
    const result = replayVenueEvents({
      bookEvents: [
        bookEvent(),
        bookEvent({
          eventType: "delta",
          bids: [{ price: 100.5, size: 2 }],
          asks: [],
          firstSequence: 102,
          previousSequence: 98,
          sequence: 102,
          isBootstrap: false
        })
      ],
      activeSubscriptions: 1,
      expectedSubscriptions: 1,
      nowMs
    });

    expect(result.venueQuality.status).toBe("recovering");
    expect(result.bookReplay.finalBookQuality[0]?.reasonCodes).toContain("sequence_gap");
    expect(result.counts.sequenceGaps).toBe(1);
    expect(result.counts.recoveryEvents).toBe(1);
  });

  it("degrades crossed books with crossed_book", () => {
    const result = replayVenueEvents({
      bookEvents: [bookEvent({ bids: [{ price: 102, size: 1 }], asks: [{ price: 101, size: 1 }] })],
      activeSubscriptions: 1,
      expectedSubscriptions: 1,
      nowMs
    });

    expect(result.venueQuality.status).toBe("degraded");
    expect(result.bookReplay.finalBookQuality[0]?.reasonCodes).toContain("crossed_book");
    expect(result.counts.crossedBooks).toBe(1);
  });

  it("returns stale venue quality when replayed books are stale", () => {
    const result = replayVenueEvents({
      bookEvents: [bookEvent()],
      activeSubscriptions: 1,
      expectedSubscriptions: 1,
      freshnessBudgetMs: 500,
      nowMs
    });

    expect(result.venueQuality.status).toBe("stale");
    expect(result.bookReplay.finalBookQuality[0]?.reasonCodes).toContain("stale_book");
    expect(result.counts.staleSnapshots).toBe(1);
  });

  it("replays Hyperliquid snapshot-like books as healthy with weaker gap detection notes", () => {
    const result = replayVenueEvents({
      bookEvents: [
        bookEvent({
          exchange: "hyperliquid",
          symbol: "BTCUSDT",
          venueSymbol: "BTC",
          eventType: "snapshot",
          sequence: null,
          previousSequence: null,
          firstSequence: null,
          rawChannel: "l2Book"
        })
      ],
      activeSubscriptions: 1,
      expectedSubscriptions: 1,
      nowMs
    });

    expect(result.venueQuality.status).toBe("healthy");
    expect(result.counts.sequenceGaps).toBe(0);
    expect([...result.venueQuality.notes, ...(result.bookReplay.finalBookQuality[0]?.notes ?? [])].join(" ")).toContain("weaker gap detection");
  });

  it("degrades venue quality when subscriptions are missing", () => {
    const result = replayVenueEvents({
      bookEvents: [bookEvent()],
      activeSubscriptions: 1,
      expectedSubscriptions: 2,
      nowMs
    });

    expect(result.venueQuality.status).toBe("degraded");
    expect(result.venueQuality.warnings.join(" ")).toContain("active subscriptions 1 below expected 2");
  });
});

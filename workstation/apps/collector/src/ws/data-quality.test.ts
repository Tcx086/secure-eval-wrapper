import { describe, expect, it } from "vitest";
import type { OrderBookQualitySnapshot } from "@oml/shared";
import { buildVenueDataQualitySnapshot } from "./data-quality";

const nowMs = Date.parse("2026-06-28T12:00:00.000Z");

function bookQuality(overrides: Partial<OrderBookQualitySnapshot> = {}): OrderBookQualitySnapshot {
  return {
    exchange: "binance",
    marketType: "perp",
    symbol: "BTCUSDT",
    timestamp: "2026-06-28T12:00:00.000Z",
    status: "healthy",
    bestBid: 100,
    bestAsk: 101,
    midPrice: 100.5,
    spreadBps: 99.50248756218906,
    bidLevels: 1,
    askLevels: 1,
    sequence: 100,
    previousSequence: null,
    checksum: null,
    checksumValid: null,
    sequenceGap: false,
    crossedBook: false,
    staleMs: 0,
    lastEventAt: "2026-06-28T11:59:59.900Z",
    lastRestSnapshotAt: null,
    lastRecoveryAt: null,
    recoveryCount: 0,
    droppedEventCount: 0,
    reasonCodes: [],
    notes: [],
    ...overrides
  };
}

describe("venue data quality snapshot helper", () => {
  it("is healthy when expected subscriptions are active and books are healthy", () => {
    const snapshot = buildVenueDataQualitySnapshot({
      exchange: "binance",
      marketType: "perp",
      symbols: ["BTCUSDT"],
      connectionState: "open",
      activeSubscriptions: 3,
      expectedSubscriptions: 3,
      lastHeartbeatAt: "2026-06-28T11:59:59.000Z",
      latestTradeAt: "2026-06-28T11:59:59.950Z",
      bookQuality: [bookQuality()],
      nowMs
    });

    expect(snapshot.status).toBe("healthy");
    expect(snapshot.websocketConnected).toBe(true);
    expect(snapshot.heartbeatAgeMs).toBe(1000);
    expect(snapshot.latestBookAt).toBe("2026-06-28T11:59:59.900Z");
    expect(snapshot.warnings).toEqual([]);
  });

  it("degrades when connection is open but active subscriptions are below expected", () => {
    const snapshot = buildVenueDataQualitySnapshot({
      exchange: "binance",
      marketType: "perp",
      symbols: ["BTCUSDT"],
      connectionState: "open",
      activeSubscriptions: 2,
      expectedSubscriptions: 3,
      lastHeartbeatAt: "2026-06-28T11:59:59.000Z",
      bookQuality: [bookQuality()],
      nowMs
    });

    expect(snapshot.status).toBe("degraded");
    expect(snapshot.warnings.join(" ")).toContain("active subscriptions 2 below expected 3");
  });

  it("is stale when heartbeat age exceeds budget", () => {
    const snapshot = buildVenueDataQualitySnapshot({
      exchange: "binance",
      marketType: "perp",
      symbols: ["BTCUSDT"],
      connectionState: "open",
      activeSubscriptions: 3,
      expectedSubscriptions: 3,
      lastHeartbeatAt: "2026-06-28T11:58:00.000Z",
      heartbeatTimeoutMs: 30_000,
      bookQuality: [bookQuality()],
      nowMs
    });

    expect(snapshot.status).toBe("stale");
    expect(snapshot.warnings).toContain("heartbeat age exceeded freshness budget");
  });

  it("is recovering when any book is recovering", () => {
    const snapshot = buildVenueDataQualitySnapshot({
      exchange: "binance",
      marketType: "perp",
      symbols: ["BTCUSDT"],
      connectionState: "open",
      activeSubscriptions: 3,
      expectedSubscriptions: 3,
      lastHeartbeatAt: "2026-06-28T11:59:59.000Z",
      bookQuality: [bookQuality({ status: "recovering", sequenceGap: true, reasonCodes: ["sequence_gap"] })],
      nowMs
    });

    expect(snapshot.status).toBe("recovering");
  });

  it("degrades when healthy books are rate limited", () => {
    const snapshot = buildVenueDataQualitySnapshot({
      exchange: "binance",
      marketType: "perp",
      symbols: ["BTCUSDT"],
      connectionState: "open",
      activeSubscriptions: 3,
      expectedSubscriptions: 3,
      lastHeartbeatAt: "2026-06-28T11:59:59.000Z",
      rateLimited: true,
      bookQuality: [bookQuality()],
      nowMs
    });

    expect(snapshot.status).toBe("degraded");
    expect(snapshot.rateLimited).toBe(true);
  });

  it("degrades when required fields are missing", () => {
    const snapshot = buildVenueDataQualitySnapshot({
      exchange: "binance",
      marketType: "perp",
      symbols: ["BTCUSDT"],
      connectionState: "open",
      activeSubscriptions: 3,
      expectedSubscriptions: 3,
      lastHeartbeatAt: "2026-06-28T11:59:59.000Z",
      missingFields: ["trades"],
      bookQuality: [bookQuality()],
      nowMs
    });

    expect(snapshot.status).toBe("degraded");
    expect(snapshot.warnings).toContain("missing required fields: trades");
  });

  it("is unavailable when connectionState is unavailable regardless of book state", () => {
    const snapshot = buildVenueDataQualitySnapshot({
      exchange: "binance",
      marketType: "perp",
      symbols: ["BTCUSDT"],
      connectionState: "unavailable",
      activeSubscriptions: 0,
      expectedSubscriptions: 3,
      lastHeartbeatAt: "2026-06-28T11:59:59.000Z",
      bookQuality: [bookQuality()],
      nowMs
    });

    expect(snapshot.status).toBe("unavailable");
    expect(snapshot.source).toBe("unavailable");
  });

  it("degrades when expected book quality is missing", () => {
    const snapshot = buildVenueDataQualitySnapshot({
      exchange: "binance",
      marketType: "perp",
      symbols: ["BTCUSDT", "ETHUSDT"],
      connectionState: "open",
      activeSubscriptions: 6,
      expectedSubscriptions: 6,
      lastHeartbeatAt: "2026-06-28T11:59:59.000Z",
      bookQuality: [bookQuality({ symbol: "BTCUSDT" })],
      nowMs
    });

    expect(snapshot.status).toBe("degraded");
    expect(snapshot.warnings.join(" ")).toContain("ETHUSDT");
  });

  it("is stale when any book quality is stale", () => {
    const snapshot = buildVenueDataQualitySnapshot({
      exchange: "binance",
      marketType: "perp",
      symbols: ["BTCUSDT"],
      connectionState: "open",
      activeSubscriptions: 3,
      expectedSubscriptions: 3,
      lastHeartbeatAt: "2026-06-28T11:59:59.000Z",
      bookQuality: [bookQuality({ status: "stale", reasonCodes: ["stale_book"] })],
      nowMs
    });

    expect(snapshot.status).toBe("stale");
  });
});

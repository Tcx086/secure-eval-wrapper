import { describe, expect, it } from "vitest";
import { normalizeBybitOrderBook, normalizeBybitTrades } from "./bybit-normalizer";

const receivedAt = "2026-06-28T12:00:01.000Z";

describe("Bybit WebSocket normalizer", () => {
  it("normalizes an orderbook snapshot into a book event", () => {
    const event = normalizeBybitOrderBook(bybitBookMessage("snapshot"), { receivedAt });

    expect(event).toMatchObject({
      exchange: "bybit",
      marketType: "perp",
      symbol: "BTCUSDT",
      venueSymbol: "BTCUSDT",
      source: "websocket",
      eventType: "snapshot",
      firstSequence: 10_001,
      sequence: 12345,
      previousSequence: null,
      checksum: null,
      rawChannel: "orderbook.50.BTCUSDT"
    });
    expect(event.bids).toEqual([{ price: 50000, size: 1.25 }]);
    expect(event.asks).toEqual([{ price: 50001, size: 0.75 }]);
  });

  it("normalizes an orderbook delta", () => {
    const event = normalizeBybitOrderBook(bybitBookMessage("delta"), { receivedAt });

    expect(event.eventType).toBe("delta");
    expect(event.sequence).toBe(12345);
  });

  it("normalizes trades with conservative side mapping", () => {
    const events = normalizeBybitTrades(
      {
        topic: "publicTrade.BTCUSDT",
        type: "snapshot",
        ts: 1_782_645_600_000,
        data: [
          { T: 1_782_645_599_900, s: "BTCUSDT", S: "Buy", v: "0.15", p: "50000.50", i: "1", BT: false },
          { T: 1_782_645_599_950, s: "BTCUSDT", S: "Sell", v: "0.20", p: "50000.25", i: "2", BT: true }
        ]
      },
      { receivedAt }
    );

    expect(events).toHaveLength(2);
    expect(events[0]).toMatchObject({
      exchange: "bybit",
      symbol: "BTCUSDT",
      venueSymbol: "BTCUSDT",
      source: "websocket",
      tradeId: "1",
      sequence: "1",
      side: "buy",
      price: 50000.5,
      size: 0.15,
      rawChannel: "publicTrade.BTCUSDT",
      isBlockTrade: false
    });
    expect(events[1]).toMatchObject({ side: "sell", isBlockTrade: true });
  });

  it("rejects invalid book price or size", () => {
    expect(() => normalizeBybitOrderBook(bybitBookMessage("snapshot", { b: [["NaN", "1.25"]] }), { receivedAt })).toThrow(/Bybit bid price must be a finite number/);
    expect(() => normalizeBybitOrderBook(bybitBookMessage("snapshot", { a: [["50001", "-1"]] }), { receivedAt })).toThrow(/Bybit ask size must be non-negative/);
  });

  it("rejects invalid trade price or size", () => {
    expect(() =>
      normalizeBybitTrades(
        { topic: "publicTrade.BTCUSDT", data: [{ T: 1_782_645_599_900, s: "BTCUSDT", S: "Buy", v: "0.15", p: "NaN", i: "1" }] },
        { receivedAt }
      )
    ).toThrow(/Bybit trade price must be a finite number/);

    expect(() =>
      normalizeBybitTrades(
        { topic: "publicTrade.BTCUSDT", data: [{ T: 1_782_645_599_900, s: "BTCUSDT", S: "Buy", v: "0", p: "50000.50", i: "1" }] },
        { receivedAt }
      )
    ).toThrow(/Bybit trade size must be a positive number/);
  });

  it("rejects missing symbol without a fallback", () => {
    expect(() =>
      normalizeBybitOrderBook(
        {
          topic: "orderbook.50",
          type: "snapshot",
          ts: 1_782_645_600_000,
          data: { b: [["50000.00", "1.25"]], a: [["50001.00", "0.75"]], u: 12345 }
        },
        { receivedAt }
      )
    ).toThrow(/Bybit symbol must be a non-empty string/);
  });

  it("does not retain raw payload sentinel fields", () => {
    const event = normalizeBybitOrderBook(bybitBookMessage("snapshot", { rawPayloadSentinel: "RAW_PAYLOAD_MARKER" }), { receivedAt });

    expect(JSON.stringify(event)).not.toContain("RAW_PAYLOAD_MARKER");
  });

  it("rejects unsupported trade side values", () => {
    expect(() =>
      normalizeBybitTrades(
        { topic: "publicTrade.BTCUSDT", data: [{ T: 1_782_645_599_900, s: "BTCUSDT", S: "Hold", v: "0.15", p: "50000.50", i: "1" }] },
        { receivedAt }
      )
    ).toThrow(/Bybit trade payload does not expose a supported side field/);
  });
});

function bybitBookMessage(type: "snapshot" | "delta", overrides: Record<string, unknown> = {}) {
  return {
    topic: "orderbook.50.BTCUSDT",
    type,
    ts: 1_782_645_600_000,
    data: {
      s: "BTCUSDT",
      b: [["50000.00", "1.25"]],
      a: [["50001.00", "0.75"]],
      u: 12345,
      seq: 10_001,
      cts: 1_782_645_599_900,
      ...overrides
    }
  };
}

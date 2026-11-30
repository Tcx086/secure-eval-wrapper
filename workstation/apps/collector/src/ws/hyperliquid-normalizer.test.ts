import { describe, expect, it } from "vitest";
import { normalizeHyperliquidL2Book, normalizeHyperliquidTrades } from "./hyperliquid-normalizer";

const receivedAt = "2026-06-28T12:00:01.000Z";

describe("Hyperliquid WebSocket normalizer", () => {
  it("normalizes l2Book into a book snapshot", () => {
    const event = normalizeHyperliquidL2Book(
      {
        channel: "l2Book",
        data: {
          coin: "BTC",
          time: 1_782_645_600_000,
          levels: [
            [{ px: "50000.00", sz: "1.25", n: 2 }],
            [{ px: "50001.00", sz: "0.75", n: 1 }]
          ]
        }
      },
      { receivedAt }
    );

    expect(event).toMatchObject({
      exchange: "hyperliquid",
      marketType: "perp",
      symbol: "BTCUSDT",
      venueSymbol: "BTC",
      source: "websocket",
      eventType: "snapshot",
      sequence: null,
      previousSequence: null,
      checksum: null,
      rawChannel: "l2Book"
    });
    expect(event.bids).toEqual([{ price: 50000, size: 1.25 }]);
    expect(event.asks).toEqual([{ price: 50001, size: 0.75 }]);
  });

  it("normalizes trades into trade events", () => {
    const events = normalizeHyperliquidTrades(
      {
        channel: "trades",
        data: [
          { coin: "BTC", side: "B", px: "50000.50", sz: "0.15", time: 1_782_645_599_900, tid: 12345 },
          { coin: "BTC", side: "A", px: "50000.25", sz: "0.20", time: 1_782_645_599_950, tid: 12346 }
        ]
      },
      { receivedAt }
    );

    expect(events).toHaveLength(2);
    expect(events[0]).toMatchObject({
      exchange: "hyperliquid",
      symbol: "BTCUSDT",
      venueSymbol: "BTC",
      source: "websocket",
      tradeId: "12345",
      sequence: null,
      side: "buy",
      price: 50000.5,
      size: 0.15,
      rawChannel: "trades"
    });
    expect(events[1].side).toBe("sell");
  });

  it("rejects trades with missing or unsupported side", () => {
    expect(() =>
      normalizeHyperliquidTrades(
        {
          channel: "trades",
          data: [{ coin: "BTC", px: "50000.50", sz: "0.15", time: 1_782_645_599_900, tid: 12345 }]
        },
        { receivedAt }
      )
    ).toThrow(/Hyperliquid trade payload does not expose a supported side field/);

    expect(() =>
      normalizeHyperliquidTrades(
        {
          channel: "trades",
          data: [{ coin: "BTC", side: "HOLD", px: "50000.50", sz: "0.15", time: 1_782_645_599_900, tid: 12345 }]
        },
        { receivedAt }
      )
    ).toThrow(/Hyperliquid trade payload does not expose a supported side field/);
  });

  it("rejects trades with invalid price or size", () => {
    expect(() =>
      normalizeHyperliquidTrades(
        {
          channel: "trades",
          data: [{ coin: "BTC", side: "B", px: "NaN", sz: "0.15", time: 1_782_645_599_900, tid: 12345 }]
        },
        { receivedAt }
      )
    ).toThrow(/Hyperliquid trade price must be a finite number/);

    expect(() =>
      normalizeHyperliquidTrades(
        {
          channel: "trades",
          data: [{ coin: "BTC", side: "B", px: "50000.50", sz: "0", time: 1_782_645_599_900, tid: 12345 }]
        },
        { receivedAt }
      )
    ).toThrow(/Hyperliquid trade size must be a positive number/);
  });

  it("rejects l2Book missing coin without a symbol fallback", () => {
    expect(() =>
      normalizeHyperliquidL2Book(
        {
          channel: "l2Book",
          data: {
            time: 1_782_645_600_000,
            levels: [
              [{ px: "50000.00", sz: "1.25", n: 2 }],
              [{ px: "50001.00", sz: "0.75", n: 1 }]
            ]
          }
        },
        { receivedAt }
      )
    ).toThrow(/Hyperliquid coin must be a non-empty string/);
  });
});

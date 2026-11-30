import { describe, expect, it } from "vitest";
import { normalizeBinanceDepthUpdate, normalizeBinanceTrade } from "./binance-normalizer";

const receivedAt = "2026-06-28T12:00:01.000Z";

describe("Binance WebSocket normalizer", () => {
  it("normalizes a depth update into a book delta", () => {
    const event = normalizeBinanceDepthUpdate(
      {
        e: "depthUpdate",
        E: 1_782_645_600_000,
        T: 1_782_645_599_999,
        s: "BTCUSDT",
        U: 101,
        u: 105,
        pu: 100,
        b: [["50000.00", "1.25"]],
        a: [["50001.00", "0.75"]]
      },
      { receivedAt, rawChannel: "btcusdt@depth@100ms" }
    );

    expect(event).toMatchObject({
      exchange: "binance",
      marketType: "perp",
      symbol: "BTCUSDT",
      venueSymbol: "BTCUSDT",
      source: "websocket",
      eventType: "delta",
      firstSequence: 101,
      sequence: 105,
      previousSequence: 100,
      checksum: null,
      rawChannel: "btcusdt@depth@100ms",
      isBootstrap: false,
      isRecovery: false
    });
    expect(event.bids).toEqual([{ price: 50000, size: 1.25 }]);
    expect(event.asks).toEqual([{ price: 50001, size: 0.75 }]);
  });

  it("normalizes an aggregate trade with taker side", () => {
    const event = normalizeBinanceTrade(
      {
        e: "aggTrade",
        E: 1_782_645_600_000,
        s: "BTCUSDT",
        a: 12345,
        p: "50000.50",
        q: "0.15",
        T: 1_782_645_599_900,
        m: false
      },
      { receivedAt, rawChannel: "btcusdt@aggTrade" }
    );

    expect(event).toMatchObject({
      exchange: "binance",
      symbol: "BTCUSDT",
      venueSymbol: "BTCUSDT",
      source: "websocket",
      tradeId: "12345",
      sequence: 12345,
      side: "buy",
      price: 50000.5,
      size: 0.15,
      rawChannel: "btcusdt@aggTrade"
    });
  });

  it("rejects a trade with NaN price", () => {
    expect(() =>
      normalizeBinanceTrade(
        {
          e: "aggTrade",
          E: 1_782_645_600_000,
          s: "BTCUSDT",
          a: 12345,
          p: "NaN",
          q: "0.15",
          T: 1_782_645_599_900,
          m: false
        },
        { receivedAt }
      )
    ).toThrow(/Binance trade price must be a finite number/);
  });

  it("rejects zero or negative trade size", () => {
    for (const size of ["0", "-0.15"]) {
      expect(() =>
        normalizeBinanceTrade(
          {
            e: "aggTrade",
            E: 1_782_645_600_000,
            s: "BTCUSDT",
            a: 12345,
            p: "50000.50",
            q: size,
            T: 1_782_645_599_900,
            m: false
          },
          { receivedAt }
        )
      ).toThrow(/Binance trade size must be a positive number/);
    }
  });

  it("ignores malformed individual depth levels", () => {
    const event = normalizeBinanceDepthUpdate(
      {
        e: "depthUpdate",
        E: 1_782_645_600_000,
        s: "BTCUSDT",
        U: 101,
        u: 105,
        pu: 100,
        b: [["50000.00", "1.25"], ["bad", "1"], ["50002.00", "-1"], ["50003.00", "0"]],
        a: [["50001.00", "0.75"], ["0", "1"], ["50004.00", "bad"]]
      },
      { receivedAt }
    );

    expect(event.bids).toEqual([
      { price: 50000, size: 1.25 },
      { price: 50003, size: 0 }
    ]);
    expect(event.asks).toEqual([{ price: 50001, size: 0.75 }]);
  });

  it("rejects a depth update missing symbol without an option fallback", () => {
    expect(() =>
      normalizeBinanceDepthUpdate(
        {
          e: "depthUpdate",
          E: 1_782_645_600_000,
          U: 101,
          u: 105,
          pu: 100,
          b: [["50000.00", "1.25"]],
          a: [["50001.00", "0.75"]]
        },
        { receivedAt }
      )
    ).toThrow(/Binance symbol must be a non-empty string/);
  });
});

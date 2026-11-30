import { describe, expect, it } from "vitest";
import { normalizeOkxBook, normalizeOkxTrades } from "./okx-normalizer";

const receivedAt = "2026-06-28T12:00:01.000Z";

describe("OKX WebSocket normalizer", () => {
  it("normalizes a books snapshot into a book event", () => {
    const event = normalizeOkxBook(okxBookMessage("snapshot"), { receivedAt });

    expect(event).toMatchObject({
      exchange: "okx",
      marketType: "perp",
      symbol: "BTCUSDT",
      venueSymbol: "BTC-USDT-SWAP",
      source: "websocket",
      eventType: "snapshot",
      sequence: "101",
      previousSequence: "100",
      checksum: "123456",
      rawChannel: "books"
    });
    expect(event.bids).toEqual([{ price: 50000, size: 1.25 }]);
    expect(event.asks).toEqual([{ price: 50001, size: 0.75 }]);
  });

  it("normalizes a books update into a book delta", () => {
    const event = normalizeOkxBook(okxBookMessage("update"), { receivedAt });

    expect(event.eventType).toBe("delta");
    expect(event.sequence).toBe("101");
  });

  it("normalizes trades with conservative side mapping", () => {
    const events = normalizeOkxTrades(
      {
        arg: { channel: "trades", instId: "BTC-USDT-SWAP" },
        data: [
          { instId: "BTC-USDT-SWAP", tradeId: "1", px: "50000.50", sz: "0.15", side: "buy", ts: 1_782_645_599_900 },
          { instId: "BTC-USDT-SWAP", tradeId: "2", px: "50000.25", sz: "0.20", side: "sell", ts: 1_782_645_599_950 }
        ]
      },
      { receivedAt }
    );

    expect(events).toHaveLength(2);
    expect(events[0]).toMatchObject({
      exchange: "okx",
      symbol: "BTCUSDT",
      venueSymbol: "BTC-USDT-SWAP",
      source: "websocket",
      tradeId: "1",
      sequence: "1",
      side: "buy",
      price: 50000.5,
      size: 0.15,
      rawChannel: "trades"
    });
    expect(events[1].side).toBe("sell");
  });

  it("rejects invalid book price or size", () => {
    expect(() => normalizeOkxBook(okxBookMessage("snapshot", { bids: [["NaN", "1.25"]] }), { receivedAt })).toThrow(/OKX bid price must be a finite number/);
    expect(() => normalizeOkxBook(okxBookMessage("snapshot", { asks: [["50001", "-1"]] }), { receivedAt })).toThrow(/OKX ask size must be non-negative/);
  });

  it("rejects invalid trade price or size", () => {
    expect(() =>
      normalizeOkxTrades(
        { arg: { channel: "trades", instId: "BTC-USDT-SWAP" }, data: [{ instId: "BTC-USDT-SWAP", tradeId: "1", px: "NaN", sz: "0.15", side: "buy", ts: 1_782_645_599_900 }] },
        { receivedAt }
      )
    ).toThrow(/OKX trade price must be a finite number/);

    expect(() =>
      normalizeOkxTrades(
        { arg: { channel: "trades", instId: "BTC-USDT-SWAP" }, data: [{ instId: "BTC-USDT-SWAP", tradeId: "1", px: "50000.50", sz: "0", side: "buy", ts: 1_782_645_599_900 }] },
        { receivedAt }
      )
    ).toThrow(/OKX trade size must be a positive number/);
  });

  it("rejects missing instrument without a fallback", () => {
    expect(() =>
      normalizeOkxBook(
        {
          arg: { channel: "books" },
          action: "snapshot",
          data: [{ ts: 1_782_645_600_000, bids: [["50000.00", "1.25"]], asks: [["50001.00", "0.75"]] }]
        },
        { receivedAt }
      )
    ).toThrow(/OKX instrument must be a non-empty string/);
  });

  it("does not retain raw payload sentinel fields", () => {
    const event = normalizeOkxBook(
      okxBookMessage("snapshot", { rawPayloadSentinel: "RAW_PAYLOAD_MARKER" }),
      { receivedAt }
    );

    expect(JSON.stringify(event)).not.toContain("RAW_PAYLOAD_MARKER");
  });

  it("rejects unsupported trade side values", () => {
    expect(() =>
      normalizeOkxTrades(
        { arg: { channel: "trades", instId: "BTC-USDT-SWAP" }, data: [{ instId: "BTC-USDT-SWAP", tradeId: "1", px: "50000.50", sz: "0.15", side: "hold", ts: 1_782_645_599_900 }] },
        { receivedAt }
      )
    ).toThrow(/OKX trade payload does not expose a supported side field/);
  });
});

function okxBookMessage(action: "snapshot" | "update", overrides: Record<string, unknown> = {}) {
  return {
    arg: { channel: "books", instId: "BTC-USDT-SWAP" },
    action,
    data: [
      {
        instId: "BTC-USDT-SWAP",
        ts: 1_782_645_600_000,
        seqId: "101",
        prevSeqId: "100",
        checksum: "123456",
        bids: [["50000.00", "1.25", "0", "2"]],
        asks: [["50001.00", "0.75", "0", "1"]],
        ...overrides
      }
    ]
  };
}

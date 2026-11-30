import { describe, expect, it } from "vitest";
import { normalizeBitgetBook, normalizeBitgetTrades } from "./bitget-normalizer";

const receivedAt = "2026-06-28T12:00:00.000Z";

describe("Bitget WebSocket normalizer", () => {
  it("normalizes synthetic book snapshot and update messages", () => {
    const snapshot = normalizeBitgetBook(bitgetBookMessage("snapshot"), { receivedAt });
    const update = normalizeBitgetBook(bitgetBookMessage("update", { seq: "102" }), { receivedAt });

    expect(snapshot).toMatchObject({
      exchange: "bitget",
      marketType: "perp",
      symbol: "BTCUSDT",
      venueSymbol: "BTCUSDT",
      source: "websocket",
      eventType: "snapshot",
      timestamp: "2026-06-28T12:00:00.000Z",
      bids: [{ price: 50000, size: 1.25 }],
      asks: [{ price: 50001, size: 0.75 }],
      sequence: "101",
      checksum: "123456",
      rawChannel: "books"
    });
    expect(update.eventType).toBe("delta");
    expect(update.sequence).toBe("102");
  });

  it("normalizes synthetic trade messages and preserves conservative side mapping", () => {
    const [buy, sell] = normalizeBitgetTrades(bitgetTradeMessage({ side: "buy" }), { receivedAt });
    const [sellTrade] = normalizeBitgetTrades(bitgetTradeMessage({ side: "sell", tradeId: "2" }), { receivedAt });

    expect(buy).toMatchObject({
      exchange: "bitget",
      symbol: "BTCUSDT",
      venueSymbol: "BTCUSDT",
      timestamp: "2026-06-28T11:59:59.900Z",
      tradeId: "1",
      sequence: "1",
      side: "buy",
      price: 50000.5,
      size: 0.15,
      rawChannel: "trade"
    });
    expect(sell.side).toBe("buy");
    expect(sellTrade.side).toBe("sell");
    expect(() => normalizeBitgetTrades(bitgetTradeMessage({ side: "bid" }), { receivedAt })).toThrow(/supported side/);
  });

  it("rejects invalid book and trade price or size", () => {
    expect(() => normalizeBitgetBook(bitgetBookMessage("snapshot", { bids: [["NaN", "1.25"]] }), { receivedAt })).toThrow(
      /Bitget bid price must be a finite number/
    );
    expect(() => normalizeBitgetBook(bitgetBookMessage("snapshot", { asks: [["50001", "-1"]] }), { receivedAt })).toThrow(
      /Bitget ask size must be non-negative/
    );
    expect(() => normalizeBitgetTrades(bitgetTradeMessage({ price: "0" }), { receivedAt })).toThrow(/Bitget trade price must be a positive number/);
    expect(() => normalizeBitgetTrades(bitgetTradeMessage({ size: "NaN" }), { receivedAt })).toThrow(/Bitget trade size must be a finite number/);
  });

  it("rejects missing instrument without a fallback", () => {
    const message = {
      action: "snapshot",
      arg: { instType: "USDT-FUTURES", channel: "books" },
      data: [{ ts: Date.parse("2026-06-28T12:00:00.000Z"), bids: [["50000.00", "1.25"]], asks: [["50001.00", "0.75"]] }]
    };

    expect(() => normalizeBitgetBook(message, { receivedAt })).toThrow(/Bitget instrument/);
    expect(() => normalizeBitgetBook(message, { receivedAt, venueSymbol: "BTCUSDT" })).not.toThrow();
  });

  it("does not include raw payload sentinels in normalized output", () => {
    const event = normalizeBitgetBook(bitgetBookMessage("snapshot", { rawPayloadSentinel: "RAW_PAYLOAD_MARKER" }), { receivedAt });
    const [trade] = normalizeBitgetTrades(bitgetTradeMessage({ rawPayloadSentinel: "RAW_PAYLOAD_MARKER" }), { receivedAt });

    expect(JSON.stringify(event)).not.toContain("RAW_PAYLOAD_MARKER");
    expect(JSON.stringify(trade)).not.toContain("RAW_PAYLOAD_MARKER");
  });
});

function bitgetBookMessage(action: "snapshot" | "update", overrides: Record<string, unknown> = {}) {
  return {
    action,
    arg: { instType: "USDT-FUTURES", channel: "books", instId: "BTCUSDT" },
    data: [
      {
        instId: "BTCUSDT",
        ts: Date.parse("2026-06-28T12:00:00.000Z"),
        seq: "101",
        checksum: "123456",
        bids: [["50000.00", "1.25"]],
        asks: [["50001.00", "0.75"]],
        ...overrides
      }
    ]
  };
}

function bitgetTradeMessage(overrides: Record<string, unknown> = {}) {
  return {
    action: "snapshot",
    arg: { instType: "USDT-FUTURES", channel: "trade", instId: "BTCUSDT" },
    data: [
      {
        instId: "BTCUSDT",
        tradeId: "1",
        price: "50000.50",
        size: "0.15",
        side: "buy",
        ts: Date.parse("2026-06-28T11:59:59.900Z"),
        ...overrides
      },
      {
        instId: "BTCUSDT",
        tradeId: "1b",
        price: "50000.60",
        size: "0.05",
        side: "buy",
        ts: Date.parse("2026-06-28T11:59:59.950Z")
      }
    ]
  };
}

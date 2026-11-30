import { describe, expect, it } from "vitest";
import { normalizeDeribitBook, normalizeDeribitTrades } from "./deribit-normalizer";

const receivedAt = "2026-06-28T12:00:00.000Z";

describe("Deribit WebSocket normalizer", () => {
  it("normalizes synthetic book snapshot and change messages", () => {
    const snapshot = normalizeDeribitBook(deribitBookMessage(), { receivedAt });
    const change = normalizeDeribitBook(deribitBookMessage({ prev_change_id: 100, change_id: 101, bids: [["change", "50000.00", "1.5"]] }), {
      receivedAt
    });

    expect(snapshot).toMatchObject({
      exchange: "deribit",
      marketType: "perp",
      symbol: "BTCUSDT",
      venueSymbol: "BTC-PERPETUAL",
      source: "websocket",
      eventType: "snapshot",
      timestamp: "2026-06-28T12:00:00.000Z",
      bids: [{ price: 50000, size: 1.25 }],
      asks: [{ price: 50001, size: 0.75 }],
      sequence: 100,
      previousSequence: null,
      checksum: null,
      rawChannel: "book.BTC-PERPETUAL.100ms"
    });
    expect(change.eventType).toBe("delta");
    expect(change.previousSequence).toBe(100);
    expect(change.sequence).toBe(101);
  });

  it("normalizes synthetic trade messages and preserves conservative side mapping", () => {
    const [buy] = normalizeDeribitTrades(deribitTradeMessage({ direction: "buy" }), { receivedAt });
    const [sell] = normalizeDeribitTrades(deribitTradeMessage({ direction: "sell", trade_id: "2" }), { receivedAt });

    expect(buy).toMatchObject({
      exchange: "deribit",
      symbol: "BTCUSDT",
      venueSymbol: "BTC-PERPETUAL",
      timestamp: "2026-06-28T11:59:59.900Z",
      tradeId: "1",
      sequence: 10,
      side: "buy",
      price: 50000.5,
      size: 0.15,
      rawChannel: "trades.BTC-PERPETUAL.100ms"
    });
    expect(sell.side).toBe("sell");
    expect(() => normalizeDeribitTrades(deribitTradeMessage({ direction: "bid" }), { receivedAt })).toThrow(/supported side/);
  });

  it("rejects invalid book and trade price or size", () => {
    expect(() => normalizeDeribitBook(deribitBookMessage({ bids: [["new", "NaN", "1.25"]] }), { receivedAt })).toThrow(
      /Deribit bid price must be a finite number/
    );
    expect(() => normalizeDeribitBook(deribitBookMessage({ asks: [["50001", "-1"]] }), { receivedAt })).toThrow(
      /Deribit ask size must be non-negative/
    );
    expect(() => normalizeDeribitTrades(deribitTradeMessage({ price: "0" }), { receivedAt })).toThrow(
      /Deribit trade price must be a positive number/
    );
    expect(() => normalizeDeribitTrades(deribitTradeMessage({ amount: "NaN" }), { receivedAt })).toThrow(
      /Deribit trade size must be a finite number/
    );
  });

  it("rejects missing instrument without a fallback", () => {
    const message = {
      jsonrpc: "2.0",
      method: "subscription",
      params: {
        channel: "book",
        data: { timestamp: Date.parse("2026-06-28T12:00:00.000Z"), change_id: 100, bids: [["new", "50000.00", "1.25"]], asks: [["50001.00", "0.75"]] }
      }
    };

    expect(() => normalizeDeribitBook(message, { receivedAt })).toThrow(/Deribit instrument/);
    expect(() => normalizeDeribitBook(message, { receivedAt, venueSymbol: "BTC-PERPETUAL" })).not.toThrow();
  });

  it("does not include raw payload sentinels in normalized output", () => {
    const event = normalizeDeribitBook(deribitBookMessage({ rawPayloadSentinel: "RAW_PAYLOAD_MARKER" }), { receivedAt });
    const [trade] = normalizeDeribitTrades(deribitTradeMessage({ rawPayloadSentinel: "RAW_PAYLOAD_MARKER" }), { receivedAt });

    expect(JSON.stringify(event)).not.toContain("RAW_PAYLOAD_MARKER");
    expect(JSON.stringify(trade)).not.toContain("RAW_PAYLOAD_MARKER");
  });

  it("preserves native Deribit venue symbols", () => {
    const event = normalizeDeribitBook(deribitBookMessage({ instrument_name: "ETH-PERPETUAL" }), { receivedAt });

    expect(event.symbol).toBe("ETHUSDT");
    expect(event.venueSymbol).toBe("ETH-PERPETUAL");
  });
});

function deribitBookMessage(overrides: Record<string, unknown> = {}) {
  return {
    jsonrpc: "2.0",
    method: "subscription",
    params: {
      channel: "book.BTC-PERPETUAL.100ms",
      data: {
        timestamp: Date.parse("2026-06-28T12:00:00.000Z"),
        instrument_name: "BTC-PERPETUAL",
        change_id: 100,
        bids: [["new", "50000.00", "1.25"]],
        asks: [["50001.00", "0.75"]],
        ...overrides
      }
    }
  };
}

function deribitTradeMessage(overrides: Record<string, unknown> = {}) {
  return {
    jsonrpc: "2.0",
    method: "subscription",
    params: {
      channel: "trades.BTC-PERPETUAL.100ms",
      data: [
        {
          timestamp: Date.parse("2026-06-28T11:59:59.900Z"),
          instrument_name: "BTC-PERPETUAL",
          trade_id: "1",
          trade_seq: 10,
          direction: "buy",
          price: "50000.50",
          amount: "0.15",
          ...overrides
        }
      ]
    }
  };
}

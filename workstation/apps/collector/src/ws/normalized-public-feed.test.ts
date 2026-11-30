import type { NormalizedTradeEvent } from "@oml/shared";
import { describe, expect, it } from "vitest";
import type { LiveWebSocketLike } from "./live-smoke-runner";
import { startNormalizedPublicFeed, toNormalizedPublicTrade } from "./normalized-public-feed";

describe("normalized public feed contract", () => {
  it("preserves native identity and causal availability", () => {
    const record = toNormalizedPublicTrade(
      { event: trade({ exchange: "deribit", venueSymbol: "BTC-PERPETUAL", tradeId: "native-1", sequence: 77 }), availableAt: "2026-08-14T12:00:00.002Z" }
    );
    expect(record).toMatchObject({
      venue: "deribit",
      instrument_id: "BTC-PERPETUAL",
      source_event_key: "native-1",
      source_sequence: 77,
      received_time: "2026-08-14T12:00:00.001Z",
      available_time: "2026-08-14T12:00:00.002Z"
    });
  });

  it("blocks a trade without truthful source identity", () => {
    expect(toNormalizedPublicTrade({ event: trade({ tradeId: null }), availableAt: "2026-08-14T12:00:00.002Z" })).toBeNull();
  });

  it("rejects causal time inversion", () => {
    expect(() => toNormalizedPublicTrade({ event: trade({}), availableAt: "2026-08-14T12:00:00.000Z" })).toThrow("available_time precedes received_time");
  });

  it("normalizes a spot trade through the existing OKX adapter", async () => {
    const socket = new FakeSocket();
    const records: ReturnType<typeof toNormalizedPublicTrade>[] = [];
    const session = startNormalizedPublicFeed({
      venue: "okx",
      marketType: "spot",
      symbols: ["BTCUSDT"],
      maxRuntimeMs: 1_000,
      maxMessages: 1,
      closeGraceMs: 0,
      socketFactory: () => {
        queueMicrotask(() => {
          socket.emit("open");
          socket.emit("message", JSON.stringify({ arg: { channel: "trades", instId: "BTC-USDT" }, data: [{ instId: "BTC-USDT", tradeId: "same-native-id", side: "buy", px: "60000", sz: "0.1", ts: "1786708800000" }] }));
        });
        return socket;
      },
      onEvent: (event) => records.push(event)
    });
    await session.done;
    expect(records).toEqual([expect.objectContaining({ market_type: "spot", symbol: "BTCUSDT", instrument_id: "BTC-USDT", source_event_key: "same-native-id" })]);
  });
});

type Listener = (...args: unknown[]) => void;

class FakeSocket implements LiveWebSocketLike {
  private readonly listeners = new Map<string, Listener[]>();
  on(event: string, listener: Listener): this { this.listeners.set(event, [...(this.listeners.get(event) ?? []), listener]); return this; }
  send(): void {}
  close(): void { this.emit("close"); }
  emit(event: string, ...args: unknown[]): void { for (const listener of this.listeners.get(event) ?? []) listener(...args); }
}

function trade(overrides: Partial<NormalizedTradeEvent>): NormalizedTradeEvent {
  return {
    exchange: "okx",
    marketType: "perp",
    symbol: "BTCUSDT",
    venueSymbol: "BTC-USDT-SWAP",
    source: "websocket",
    timestamp: "2026-08-14T12:00:00.000Z",
    receivedAt: "2026-08-14T12:00:00.001Z",
    tradeId: "1",
    sequence: 1,
    side: "buy",
    price: 60_000,
    size: 1,
    rawChannel: "trades",
    ...overrides
  };
}

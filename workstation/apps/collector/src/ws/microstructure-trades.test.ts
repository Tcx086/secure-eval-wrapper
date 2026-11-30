import { EventEmitter } from "node:events";
import { afterEach, expect, it, vi } from "vitest";
import { startNormalizedPublicFeed, type NormalizedPublicTradeV1 } from "./normalized-public-feed";

class Socket extends EventEmitter {
  sent: string[] = [];
  send(value: string) { this.sent.push(value); }
  close(code = 1000, reason = "closed") { this.emit("close", code, reason); }
  terminate() { this.close(1006, "transport"); }
}

function payload(venue: string, id: number) {
  const at = Date.now();
  if (venue === "binance") return JSON.stringify({ e: "aggTrade", E: at, T: at, s: "BTCUSDT", a: id, p: "50000.010", q: "0.0100", m: true });
  if (venue === "okx") return JSON.stringify({ arg: { channel: "trades", instId: "BTC-USDT-SWAP" }, data: [{ instId: "BTC-USDT-SWAP", tradeId: String(id), side: "sell", px: "50000.010", sz: "0.0100", ts: String(at) }] });
  return JSON.stringify({ topic: "publicTrade.BTCUSDT", type: "snapshot", ts: at, data: [{ s: "BTCUSDT", i: String(id), S: "Sell", p: "50000.010", v: "0.0100", T: at }] });
}

afterEach(() => { vi.clearAllTimers(); vi.useRealTimers(); });

it.each(["binance", "okx", "bybit"] as const)("%s reuses factual trades and reconnects without filling the source gap", async (venue) => {
  vi.useFakeTimers(); vi.setSystemTime(1_780_000_000_000);
  const sockets: Socket[] = [], records: NormalizedPublicTradeV1[] = [], diagnostics: Record<string, unknown>[] = [];
  const session = startNormalizedPublicFeed({ venue, symbols: ["BTCUSDT"], marketType: "perp", maxRuntimeMs: 10_000, closeGraceMs: 0,
    onEvent: (event) => records.push(event), diagnosticSink: (event) => diagnostics.push(event), socketFactory: () => {
      const socket = new Socket(); sockets.push(socket);
      setTimeout(() => socket.emit("open"), 0);
      return socket;
    } });
  await vi.advanceTimersByTimeAsync(1);
  const raw = payload(venue, 100);
  sockets[0]!.emit("message", raw);
  sockets[0]!.emit("message", raw);
  sockets[0]!.emit("message", payload(venue, 101));
  expect(records).toHaveLength(3); // Every received event retained, duplicate readiness checked after persistence.
  expect(records.map((r) => r.source_event_key)).toEqual(["100", "100", "101"]);
  expect(records[0]).toEqual(records[1]); // Same-millisecond receptions also share the runtime diagnostic identity.
  for (const record of records) {
    expect(record).toMatchObject({ schema_version: "workstation-normalized-public-trade-v1", venue, market_type: "perp", symbol: "BTCUSDT", side: "sell", price: 50000.01, size: .01 });
    expect(record.source_sequence).toBeUndefined();
    expect(Date.parse(record.available_time)).toBeGreaterThanOrEqual(Date.parse(record.received_time));
  }
  sockets[0]!.close(1006, "remote reset");
  await vi.advanceTimersByTimeAsync(1201);
  expect(sockets).toHaveLength(2);
  expect(records).toHaveLength(3);
  if (venue !== "binance") expect(sockets[1]!.sent.join(" ")).toContain(venue === "okx" ? "trades" : "publicTrade");
  sockets[1]!.emit("message", payload(venue, 102));
  expect(records).toHaveLength(4);
  expect(diagnostics.some((event) => event.event_type === "WS_RECONNECT_SCHEDULED")).toBe(true);
  expect(diagnostics.some((event) => event.event_type === "WS_CLOSE")).toBe(true);
  await vi.advanceTimersByTimeAsync(9000);
  expect((await session.done).session.stopReason).toBe("max_runtime_reached");
  expect(vi.getTimerCount()).toBe(0);
});

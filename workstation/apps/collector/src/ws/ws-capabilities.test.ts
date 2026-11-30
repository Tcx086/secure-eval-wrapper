import { describe, expect, it } from "vitest";
import {
  BINANCE_USDM_FUTURES_WS_CAPABILITY,
  BINANCE_USDM_FUTURES_WS_ROUTES,
  BITGET_USDT_FUTURES_WS_CAPABILITY,
  BYBIT_LINEAR_WS_CAPABILITY,
  DERIBIT_HEARTBEAT_INTERVAL_SECONDS,
  DERIBIT_PERP_WS_CAPABILITY,
  HYPERLIQUID_PERP_WS_CAPABILITY,
  OKX_SWAP_WS_CAPABILITY,
  WS_VENUE_CAPABILITIES
} from "./ws-capabilities";

describe("WebSocket venue capabilities", () => {
  it("declares Binance, Hyperliquid, OKX, Bybit, Bitget, and Deribit public perp capabilities", () => {
    expect(WS_VENUE_CAPABILITIES.filter((capability) => capability.marketType === "perp").map((capability) => capability.exchange)).toEqual(["binance", "hyperliquid", "okx", "bybit", "bitget", "deribit"]);
    expect(WS_VENUE_CAPABILITIES.filter((capability) => capability.marketType === "spot").map((capability) => capability.exchange)).toEqual(["binance", "okx", "bybit", "bitget", "deribit"]);
    expect(BINANCE_USDM_FUTURES_WS_CAPABILITY.marketType).toBe("perp");
    expect(HYPERLIQUID_PERP_WS_CAPABILITY.marketType).toBe("perp");
    expect(OKX_SWAP_WS_CAPABILITY.marketType).toBe("perp");
    expect(BYBIT_LINEAR_WS_CAPABILITY.marketType).toBe("perp");
    expect(BITGET_USDT_FUTURES_WS_CAPABILITY.marketType).toBe("perp");
    expect(DERIBIT_PERP_WS_CAPABILITY.marketType).toBe("perp");
  });

  it("uses public endpoints and no private account surfaces", () => {
    for (const capability of WS_VENUE_CAPABILITIES) {
      expect(capability.supportsPublicWebSocket).toBe(true);
      expect(capability.publicWebSocketEndpoint).toMatch(/^wss:\/\//);
      expect(capability.restBaseEndpoint).toMatch(/^https:\/\//);
      expect(JSON.stringify(capability).toLowerCase()).not.toContain("api key");
      expect(JSON.stringify(capability).toLowerCase()).not.toContain("listen key");
      expect(JSON.stringify(capability).toLowerCase()).not.toContain("account stream");
    }
  });

  it("declares the Deribit server-managed heartbeat contract without a periodic public/test payload", () => {
    expect(DERIBIT_HEARTBEAT_INTERVAL_SECONDS).toBe(60);
    expect(DERIBIT_PERP_WS_CAPABILITY.heartbeat).toMatchObject({
      mode: "json_rpc",
      intervalMs: 60_000,
      timeoutMs: null
    });
    expect(DERIBIT_PERP_WS_CAPABILITY.heartbeat.pingPayload).toBeUndefined();
  });

  it("describes current OKX JSON books integrity without CRC32", () => {
    expect(OKX_SWAP_WS_CAPABILITY.sequencing).toMatchObject({
      supportsSequence: true,
      supportsChecksum: false,
      sequenceFields: ["seqId", "prevSeqId"],
      checksumAlgorithm: null
    });
    expect(OKX_SWAP_WS_CAPABILITY.reconnect.recoveryTriggers).not.toContain("checksum_failure");
  });

  it("leaves every non-Deribit heartbeat contract unchanged", () => {
    expect(WS_VENUE_CAPABILITIES
      .filter((capability) => capability.exchange !== "deribit")
      .map(({ exchange, marketType, heartbeat }) => ({ exchange, marketType, mode: heartbeat.mode, intervalMs: heartbeat.intervalMs, timeoutMs: heartbeat.timeoutMs, pingPayload: heartbeat.pingPayload })))
      .toEqual([
        { exchange: "binance", marketType: "perp", mode: "server_ping", intervalMs: 180_000, timeoutMs: 600_000, pingPayload: undefined },
        { exchange: "binance", marketType: "spot", mode: "server_ping", intervalMs: 180_000, timeoutMs: 600_000, pingPayload: undefined },
        { exchange: "hyperliquid", marketType: "perp", mode: "json_rpc", intervalMs: 50_000, timeoutMs: 60_000, pingPayload: { method: "ping" } },
        { exchange: "okx", marketType: "perp", mode: "client_ping", intervalMs: 25_000, timeoutMs: 30_000, pingPayload: "ping" },
        { exchange: "okx", marketType: "spot", mode: "client_ping", intervalMs: 25_000, timeoutMs: 30_000, pingPayload: "ping" },
        { exchange: "bybit", marketType: "perp", mode: "client_ping", intervalMs: 20_000, timeoutMs: 30_000, pingPayload: { op: "ping" } },
        { exchange: "bybit", marketType: "spot", mode: "client_ping", intervalMs: 20_000, timeoutMs: 30_000, pingPayload: { op: "ping" } },
        { exchange: "bitget", marketType: "perp", mode: "client_ping", intervalMs: 30_000, timeoutMs: 120_000, pingPayload: "ping" },
        { exchange: "bitget", marketType: "spot", mode: "client_ping", intervalMs: 30_000, timeoutMs: 120_000, pingPayload: "ping" }
      ]);
  });

  it("models the current Binance USD-M PUBLIC, MARKET, and PRIVATE route split without selecting PRIVATE", () => {
    expect(BINANCE_USDM_FUTURES_WS_ROUTES).toEqual({
      PUBLIC: "wss://fstream.binance.com/public/ws",
      MARKET: "wss://fstream.binance.com/market/ws",
      PRIVATE: "wss://fstream.binance.com/private/ws"
    });
    expect(BINANCE_USDM_FUTURES_WS_CAPABILITY.publicWebSocketEndpoint).toBe(BINANCE_USDM_FUTURES_WS_ROUTES.PUBLIC);
  });
});

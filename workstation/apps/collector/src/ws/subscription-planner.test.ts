import { describe, expect, it } from "vitest";
import {
  BINANCE_SPOT_WS_CAPABILITY,
  BINANCE_USDM_FUTURES_WS_CAPABILITY,
  BITGET_SPOT_WS_CAPABILITY,
  BITGET_USDT_FUTURES_WS_CAPABILITY,
  BYBIT_SPOT_WS_CAPABILITY,
  BYBIT_LINEAR_WS_CAPABILITY,
  DERIBIT_SPOT_WS_CAPABILITY,
  DERIBIT_PERP_WS_CAPABILITY,
  HYPERLIQUID_PERP_WS_CAPABILITY,
  OKX_SPOT_WS_CAPABILITY,
  OKX_SWAP_WS_CAPABILITY
} from "./ws-capabilities";
import { buildWsSubscriptions, normalizeVenueSymbol } from "./subscription-planner";

describe("WebSocket subscription planner", () => {
  it("normalizes canonical and venue-native symbols", () => {
    expect(normalizeVenueSymbol("binance", "btc")).toMatchObject({ symbol: "BTCUSDT", venueSymbol: "BTCUSDT", streamSymbol: "btcusdt" });
    expect(normalizeVenueSymbol("hyperliquid", "ETHUSDT")).toMatchObject({ symbol: "ETHUSDT", venueSymbol: "ETH", streamSymbol: "ETH" });
    expect(normalizeVenueSymbol("okx", "BTC")).toMatchObject({ symbol: "BTCUSDT", venueSymbol: "BTC-USDT-SWAP", streamSymbol: "BTC-USDT-SWAP" });
    expect(normalizeVenueSymbol("okx", "ETH-USDT-SWAP")).toMatchObject({ symbol: "ETHUSDT", venueSymbol: "ETH-USDT-SWAP", streamSymbol: "ETH-USDT-SWAP" });
    expect(normalizeVenueSymbol("bybit", "btc")).toMatchObject({ symbol: "BTCUSDT", venueSymbol: "BTCUSDT", streamSymbol: "BTCUSDT" });
    expect(normalizeVenueSymbol("bitget", "eth")).toMatchObject({ symbol: "ETHUSDT", venueSymbol: "ETHUSDT", streamSymbol: "ETHUSDT" });
    expect(normalizeVenueSymbol("deribit", "BTC")).toMatchObject({ symbol: "BTCUSDT", venueSymbol: "BTC-PERPETUAL", streamSymbol: "BTC-PERPETUAL" });
    expect(normalizeVenueSymbol("deribit", "ETH-PERPETUAL")).toMatchObject({ symbol: "ETHUSDT", venueSymbol: "ETH-PERPETUAL", streamSymbol: "ETH-PERPETUAL" });
    expect(normalizeVenueSymbol("okx", "BTC-USDT", "spot")).toMatchObject({ symbol: "BTCUSDT", venueSymbol: "BTC-USDT" });
    expect(normalizeVenueSymbol("deribit", "ETH_USDT", "spot")).toMatchObject({ symbol: "ETHUSDT", venueSymbol: "ETH_USDT" });
    expect(normalizeVenueSymbol("binance", "BTCUSDC", "spot")).toMatchObject({ symbol: "BTCUSDC", venueSymbol: "BTCUSDC" });
  });

  it("builds the exact direct-USDT spot trade routes without derivative context", () => {
    const cases = [
      [BINANCE_SPOT_WS_CAPABILITY, "BTCUSDT", "btcusdt@aggTrade", "wss://stream.binance.com:9443/ws"],
      [OKX_SPOT_WS_CAPABILITY, "BTC-USDT", "trades:BTC-USDT", "wss://ws.okx.com:8443/ws/v5/public"],
      [BYBIT_SPOT_WS_CAPABILITY, "BTCUSDT", "publicTrade.BTCUSDT", "wss://stream.bybit.com/v5/public/spot"],
      [BITGET_SPOT_WS_CAPABILITY, "BTCUSDT", "trade:BTCUSDT", "wss://ws.bitget.com/v2/ws/public"],
      [DERIBIT_SPOT_WS_CAPABILITY, "BTC_USDT", "trades.BTC_USDT.100ms", "wss://www.deribit.com/ws/api/v2"]
    ] as const;
    for (const [capability, venueSymbol, subscriptionKey, endpoint] of cases) {
      const trade = buildWsSubscriptions(capability, ["BTCUSDT"], { includeContext: false }).find((value) => value.channelType === "trades");
      expect(trade).toMatchObject({ marketType: "spot", symbol: "BTCUSDT", venueSymbol, subscriptionKey, endpoint });
    }
    expect(buildWsSubscriptions(BITGET_SPOT_WS_CAPABILITY, ["BTCUSDT"], { includeContext: false })[0]?.payload).toMatchObject({ args: [expect.objectContaining({ instType: "SPOT" })] });
  });

  it("builds Binance book, trade, and context subscriptions for BTC and ETH", () => {
    const specs = buildWsSubscriptions(BINANCE_USDM_FUTURES_WS_CAPABILITY, ["BTC", "ETH"]);

    expect(specs).toHaveLength(6);
    expect(specs.map((spec) => spec.channelName)).toEqual(["depth", "aggTrade", "markPrice", "depth", "aggTrade", "markPrice"]);

    const btcBook = specs.find((spec) => spec.symbol === "BTCUSDT" && spec.channelType === "book");
    expect(btcBook).toMatchObject({
      venueSymbol: "BTCUSDT",
      subscriptionKey: "btcusdt@depth@100ms",
      requiresRestBootstrap: true,
      priority: "primary"
    });
    expect(btcBook).toMatchObject({ routeCategory: "PUBLIC", endpoint: "wss://fstream.binance.com/public/ws" });
    const btcTrade = specs.find((spec) => spec.symbol === "BTCUSDT" && spec.channelType === "trades");
    const ethTrade = specs.find((spec) => spec.symbol === "ETHUSDT" && spec.channelType === "trades");
    expect(btcTrade).toMatchObject({ routeCategory: "MARKET", endpoint: "wss://fstream.binance.com/market/ws", subscriptionKey: "btcusdt@aggTrade" });
    expect(ethTrade).toMatchObject({ routeCategory: "MARKET", endpoint: "wss://fstream.binance.com/market/ws", subscriptionKey: "ethusdt@aggTrade" });
    expect(specs.every((spec) => spec.routeCategory !== "PRIVATE" && !spec.endpoint.includes("/private"))).toBe(true);
    expect(btcBook?.restBootstrapEndpoint).toContain("/fapi/v1/depth?symbol=BTCUSDT");
  });

  it("builds Hyperliquid l2Book, trades, and context subscriptions for BTC and ETH", () => {
    const specs = buildWsSubscriptions(HYPERLIQUID_PERP_WS_CAPABILITY, ["BTC", "ETH"]);

    expect(specs).toHaveLength(6);
    expect(specs.map((spec) => spec.channelName)).toEqual(["l2Book", "trades", "activeAssetCtx", "l2Book", "trades", "activeAssetCtx"]);

    const btcBook = specs.find((spec) => spec.symbol === "BTCUSDT" && spec.channelType === "book");
    expect(btcBook).toMatchObject({
      venueSymbol: "BTC",
      subscriptionKey: "l2Book:BTC",
      requiresRestBootstrap: false,
      restBootstrapEndpoint: null,
      priority: "primary"
    });
  });

  it("builds OKX books, trades, and tickers subscriptions", () => {
    const specs = buildWsSubscriptions(OKX_SWAP_WS_CAPABILITY, ["BTC", "ETH"]);

    expect(specs).toHaveLength(6);
    expect(specs.map((spec) => spec.channelName)).toEqual(["books", "trades", "tickers", "books", "trades", "tickers"]);

    const btcBook = specs.find((spec) => spec.symbol === "BTCUSDT" && spec.channelType === "book");
    expect(btcBook).toMatchObject({
      venueSymbol: "BTC-USDT-SWAP",
      subscriptionKey: "books:BTC-USDT-SWAP",
      requiresRestBootstrap: false,
      restBootstrapEndpoint: null,
      priority: "primary"
    });
    expect(btcBook?.payload).toEqual({ op: "subscribe", args: [{ channel: "books", instId: "BTC-USDT-SWAP" }] });
  });

  it("builds Bybit orderbook, publicTrade, and tickers subscriptions", () => {
    const specs = buildWsSubscriptions(BYBIT_LINEAR_WS_CAPABILITY, ["BTC", "ETH"]);

    expect(specs).toHaveLength(6);
    expect(specs.map((spec) => spec.channelName)).toEqual(["orderbook.50", "publicTrade", "tickers", "orderbook.50", "publicTrade", "tickers"]);

    const btcBook = specs.find((spec) => spec.symbol === "BTCUSDT" && spec.channelType === "book");
    expect(btcBook).toMatchObject({
      venueSymbol: "BTCUSDT",
      subscriptionKey: "orderbook.50.BTCUSDT",
      requiresRestBootstrap: false,
      restBootstrapEndpoint: null,
      priority: "primary"
    });
    expect(btcBook?.payload).toEqual({ op: "subscribe", args: ["orderbook.50.BTCUSDT"] });
  });

  it("builds Bitget books, trade, and ticker subscriptions", () => {
    const specs = buildWsSubscriptions(BITGET_USDT_FUTURES_WS_CAPABILITY, ["BTC", "ETH"]);

    expect(specs).toHaveLength(6);
    expect(specs.map((spec) => spec.channelName)).toEqual(["books", "trade", "ticker", "books", "trade", "ticker"]);

    const btcBook = specs.find((spec) => spec.symbol === "BTCUSDT" && spec.channelType === "book");
    expect(btcBook).toMatchObject({
      venueSymbol: "BTCUSDT",
      subscriptionKey: "books:BTCUSDT",
      requiresRestBootstrap: false,
      restBootstrapEndpoint: null,
      priority: "primary"
    });
    expect(btcBook?.payload).toEqual({ op: "subscribe", args: [{ instType: "USDT-FUTURES", channel: "books", instId: "BTCUSDT" }] });
  });

  it("builds Deribit book, trades, and ticker subscriptions with native instrument names", () => {
    const specs = buildWsSubscriptions(DERIBIT_PERP_WS_CAPABILITY, ["BTC", "ETH"]);

    expect(specs).toHaveLength(6);
    expect(specs.map((spec) => spec.channelName)).toEqual(["book", "trades", "ticker", "book", "trades", "ticker"]);

    const btcBook = specs.find((spec) => spec.symbol === "BTCUSDT" && spec.channelType === "book");
    expect(btcBook).toMatchObject({
      venueSymbol: "BTC-PERPETUAL",
      subscriptionKey: "book.BTC-PERPETUAL.100ms",
      requiresRestBootstrap: false,
      restBootstrapEndpoint: null,
      priority: "primary"
    });
    expect(btcBook?.payload).toEqual({
      jsonrpc: "2.0",
      id: "deribit-BTCUSDT-book",
      method: "public/subscribe",
      params: { channels: ["book.BTC-PERPETUAL.100ms"] }
    });
  });
});

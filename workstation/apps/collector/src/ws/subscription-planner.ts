import type { ExchangeName, MarketType, WsSubscriptionSpec, WsVenueCapability } from "@oml/shared";
import { BINANCE_USDM_FUTURES_WS_ROUTES } from "./ws-capabilities";

export interface NormalizedVenueSymbol {
  symbol: string;
  venueSymbol: string;
  streamSymbol: string;
  base: string;
}

export interface BuildWsSubscriptionsOptions {
  depth?: number;
  updateIntervalMs?: number;
  includeContext?: boolean;
  enabled?: boolean;
}

const defaultDepth = 1000;
const defaultBinanceDepthIntervalMs = 100;

function compactSymbol(symbol: string) {
  return symbol.trim().toUpperCase().replace(/[-_/]/g, "");
}

function baseAndQuoteFromSymbol(symbol: string) {
  const nativePair = /^([A-Z0-9]+)[-_/]([A-Z0-9]+)(?:-SWAP)?$/i.exec(symbol.trim());
  if (nativePair) {
    return { base: nativePair[1].toUpperCase(), quote: nativePair[2].toUpperCase() };
  }

  const compact = compactSymbol(symbol);
  if (!compact) {
    throw new Error("symbol is required");
  }
  for (const quote of ["FDUSD", "USDT", "USDC", "USD"] as const) {
    if (compact.endsWith(quote) && compact.length > quote.length) return { base: compact.slice(0, -quote.length), quote };
  }
  return { base: compact, quote: "USDT" };
}

export function normalizeVenueSymbol(exchange: ExchangeName, symbol: string, marketType: MarketType = "perp"): NormalizedVenueSymbol {
  const rawSymbol = symbol.trim().toUpperCase();
  if (exchange === "deribit" && marketType === "perp") {
    const native = /^([A-Z0-9]+)-(?:PERPETUAL|\d{1,2}[A-Z]{3}\d{2})$/i.exec(rawSymbol);
    if (native) {
      const base = native[1].toUpperCase();
      return {
        symbol: `${base}USDT`,
        venueSymbol: rawSymbol,
        streamSymbol: rawSymbol,
        base
      };
    }
  }

  const { base, quote } = baseAndQuoteFromSymbol(symbol);
  const canonical = `${base}${quote}`;

  if (exchange === "hyperliquid") {
    if (marketType !== "perp") throw new Error("Hyperliquid spot is not in the factual native BTC/ETH universe");
    return {
      symbol: canonical,
      venueSymbol: base,
      streamSymbol: base,
      base
    };
  }

  if (exchange === "okx") {
    const venueSymbol = marketType === "spot" ? `${base}-${quote}` : `${base}-${quote}-SWAP`;
    return {
      symbol: canonical,
      venueSymbol,
      streamSymbol: venueSymbol,
      base
    };
  }

  if (exchange === "bybit" || exchange === "bitget") {
    return {
      symbol: canonical,
      venueSymbol: canonical,
      streamSymbol: canonical,
      base
    };
  }

  if (exchange === "deribit") {
    const venueSymbol = marketType === "spot" ? `${base}_${quote}` : `${base}-PERPETUAL`;
    return {
      symbol: canonical,
      venueSymbol,
      streamSymbol: venueSymbol,
      base
    };
  }

  return {
    symbol: canonical,
    venueSymbol: canonical,
    streamSymbol: canonical.toLowerCase(),
    base
  };
}

export function buildWsSubscriptions(
  capability: WsVenueCapability,
  symbols: readonly string[],
  options: BuildWsSubscriptionsOptions = {}
): WsSubscriptionSpec[] {
  if (capability.exchange === "binance") {
    return buildBinanceSubscriptions(capability, symbols, options);
  }
  if (capability.exchange === "hyperliquid") {
    return buildHyperliquidSubscriptions(capability, symbols, options);
  }
  if (capability.exchange === "okx") {
    return buildOkxSubscriptions(capability, symbols, options);
  }
  if (capability.exchange === "bybit") {
    return buildBybitSubscriptions(capability, symbols, options);
  }
  if (capability.exchange === "bitget") {
    return buildBitgetSubscriptions(capability, symbols, options);
  }
  if (capability.exchange === "deribit") {
    return buildDeribitSubscriptions(capability, symbols, options);
  }
  throw new Error(`Unsupported WebSocket venue: ${capability.exchange}`);
}

function baseSpec(
  capability: WsVenueCapability,
  normalized: NormalizedVenueSymbol,
  channelType: WsSubscriptionSpec["channelType"],
  channelName: string,
  priority: WsSubscriptionSpec["priority"],
  options: BuildWsSubscriptionsOptions
): Omit<WsSubscriptionSpec, "id" | "subscriptionKey" | "payload" | "depth" | "updateIntervalMs" | "requiresRestBootstrap" | "restBootstrapEndpoint" | "notes"> {
  return {
    exchange: capability.exchange,
    marketType: capability.marketType,
    symbol: normalized.symbol,
    venueSymbol: normalized.venueSymbol,
    endpoint: capability.publicWebSocketEndpoint,
    channelType,
    channelName,
    priority,
    enabled: options.enabled ?? true
  };
}

function buildBinanceSubscriptions(
  capability: WsVenueCapability,
  symbols: readonly string[],
  options: BuildWsSubscriptionsOptions
): WsSubscriptionSpec[] {
  const includeContext = options.includeContext ?? true;
  const depth = options.depth ?? defaultDepth;
  const updateIntervalMs = options.updateIntervalMs ?? defaultBinanceDepthIntervalMs;
  const specs: WsSubscriptionSpec[] = [];

  for (const input of symbols) {
    const normalized = normalizeVenueSymbol("binance", input, capability.marketType);
    const depthStream = `${normalized.streamSymbol}@depth@${updateIntervalMs}ms`;
    const tradeStream = `${normalized.streamSymbol}@aggTrade`;

    specs.push({
      ...baseSpec(capability, normalized, "book", "depth", "primary", options),
      endpoint: capability.marketType === "perp" ? BINANCE_USDM_FUTURES_WS_ROUTES.PUBLIC : capability.publicWebSocketEndpoint,
      routeCategory: capability.marketType === "perp" ? "PUBLIC" : undefined,
      id: `binance-${capability.marketType}-${normalized.symbol}-book-depth`,
      subscriptionKey: depthStream,
      payload: null,
      depth,
      updateIntervalMs,
      requiresRestBootstrap: true,
      restBootstrapEndpoint: `${capability.restBaseEndpoint}/${capability.marketType === "perp" ? "fapi/v1" : "api/v3"}/depth?symbol=${normalized.venueSymbol}&limit=${depth}`,
      notes: ["Binance diff depth requires REST snapshot bootstrap before applying buffered deltas."]
    });

    specs.push({
      ...baseSpec(capability, normalized, "trades", "aggTrade", "primary", options),
      endpoint: capability.marketType === "perp" ? BINANCE_USDM_FUTURES_WS_ROUTES.MARKET : capability.publicWebSocketEndpoint,
      routeCategory: capability.marketType === "perp" ? "MARKET" : undefined,
      id: `binance-${capability.marketType}-${normalized.symbol}-trades-aggTrade`,
      subscriptionKey: tradeStream,
      payload: null,
      depth: null,
      updateIntervalMs: null,
      requiresRestBootstrap: false,
      restBootstrapEndpoint: null,
      notes: ["Aggregate trade stream supplies public taker-side context via buyer-maker flag."]
    });

    if (includeContext && capability.marketType === "perp") {
      const markStream = `${normalized.streamSymbol}@markPrice@1s`;
      specs.push({
        ...baseSpec(capability, normalized, "markPrice", "markPrice", "secondary", options),
        endpoint: BINANCE_USDM_FUTURES_WS_ROUTES.MARKET,
        routeCategory: "MARKET",
        id: `binance-perp-${normalized.symbol}-context-markPrice`,
        subscriptionKey: markStream,
        payload: null,
        depth: null,
        updateIntervalMs: 1_000,
        requiresRestBootstrap: false,
        restBootstrapEndpoint: null,
        notes: ["Mark price is planned as lightweight perp context; Phase 6.1 does not normalize it yet."]
      });
    }
  }

  return specs;
}

function buildHyperliquidSubscriptions(
  capability: WsVenueCapability,
  symbols: readonly string[],
  options: BuildWsSubscriptionsOptions
): WsSubscriptionSpec[] {
  const includeContext = options.includeContext ?? true;
  const specs: WsSubscriptionSpec[] = [];

  for (const input of symbols) {
    const normalized = normalizeVenueSymbol("hyperliquid", input, capability.marketType);

    specs.push({
      ...baseSpec(capability, normalized, "book", "l2Book", "primary", options),
      id: `hyperliquid-perp-${normalized.symbol}-book-l2Book`,
      subscriptionKey: `l2Book:${normalized.venueSymbol}`,
      payload: { method: "subscribe", subscription: { type: "l2Book", coin: normalized.venueSymbol } },
      depth: null,
      updateIntervalMs: null,
      requiresRestBootstrap: false,
      restBootstrapEndpoint: null,
      notes: ["Hyperliquid l2Book is treated as snapshot-like in Phase 6.1."]
    });

    specs.push({
      ...baseSpec(capability, normalized, "trades", "trades", "primary", options),
      id: `hyperliquid-perp-${normalized.symbol}-trades`,
      subscriptionKey: `trades:${normalized.venueSymbol}`,
      payload: { method: "subscribe", subscription: { type: "trades", coin: normalized.venueSymbol } },
      depth: null,
      updateIntervalMs: null,
      requiresRestBootstrap: false,
      restBootstrapEndpoint: null,
      notes: ["Public trade stream supplies side, price, size, time, and trade id when available."]
    });

    if (includeContext) {
      specs.push({
        ...baseSpec(capability, normalized, "ticker", "activeAssetCtx", "secondary", options),
        id: `hyperliquid-perp-${normalized.symbol}-context-activeAssetCtx`,
        subscriptionKey: `activeAssetCtx:${normalized.venueSymbol}`,
        payload: { method: "subscribe", subscription: { type: "activeAssetCtx", coin: normalized.venueSymbol } },
        depth: null,
        updateIntervalMs: null,
        requiresRestBootstrap: false,
        restBootstrapEndpoint: null,
        notes: ["Active asset context is tracked as venue context; Phase 6.1 does not normalize it into shared ticker/funding types yet."]
      });
    }
  }

  return specs;
}

function buildOkxSubscriptions(
  capability: WsVenueCapability,
  symbols: readonly string[],
  options: BuildWsSubscriptionsOptions
): WsSubscriptionSpec[] {
  const includeContext = options.includeContext ?? true;
  const specs: WsSubscriptionSpec[] = [];

  for (const input of symbols) {
    const normalized = normalizeVenueSymbol("okx", input, capability.marketType);

    specs.push({
      ...baseSpec(capability, normalized, "book", "books", "primary", options),
      id: `okx-${capability.marketType}-${normalized.symbol}-book-books`,
      subscriptionKey: `books:${normalized.venueSymbol}`,
      payload: { op: "subscribe", args: [{ channel: "books", instId: normalized.venueSymbol }] },
      depth: null,
      updateIntervalMs: null,
      requiresRestBootstrap: false,
      restBootstrapEndpoint: null,
      notes: ["OKX books integrity uses seqId/prevSeqId; checksum is deprecated and descriptive only when present."]
    });

    specs.push({
      ...baseSpec(capability, normalized, "trades", "trades", "primary", options),
      id: `okx-${capability.marketType}-${normalized.symbol}-trades`,
      subscriptionKey: `trades:${normalized.venueSymbol}`,
      payload: { op: "subscribe", args: [{ channel: "trades", instId: normalized.venueSymbol }] },
      depth: null,
      updateIntervalMs: null,
      requiresRestBootstrap: false,
      restBootstrapEndpoint: null,
      notes: ["OKX public trades supply side, price, size, timestamp, and trade id when available."]
    });

    if (includeContext) {
      specs.push({
        ...baseSpec(capability, normalized, "ticker", "tickers", "secondary", options),
        id: `okx-${capability.marketType}-${normalized.symbol}-context-tickers`,
        subscriptionKey: `tickers:${normalized.venueSymbol}`,
        payload: { op: "subscribe", args: [{ channel: "tickers", instId: normalized.venueSymbol }] },
        depth: null,
        updateIntervalMs: null,
        requiresRestBootstrap: false,
        restBootstrapEndpoint: null,
        notes: ["OKX tickers are tracked as venue context; Phase 6.6 does not normalize them into shared ticker types yet."]
      });
    }
  }

  return specs;
}

function buildBybitSubscriptions(
  capability: WsVenueCapability,
  symbols: readonly string[],
  options: BuildWsSubscriptionsOptions
): WsSubscriptionSpec[] {
  const includeContext = options.includeContext ?? true;
  const specs: WsSubscriptionSpec[] = [];

  for (const input of symbols) {
    const normalized = normalizeVenueSymbol("bybit", input, capability.marketType);
    const bookTopic = `orderbook.50.${normalized.streamSymbol}`;
    const tradeTopic = `publicTrade.${normalized.streamSymbol}`;

    specs.push({
      ...baseSpec(capability, normalized, "book", "orderbook.50", "primary", options),
      id: `bybit-${capability.marketType}-${normalized.symbol}-book-orderbook-50`,
      subscriptionKey: bookTopic,
      payload: { op: "subscribe", args: [bookTopic] },
      depth: 50,
      updateIntervalMs: null,
      requiresRestBootstrap: false,
      restBootstrapEndpoint: null,
      notes: ["Bybit orderbook supplies public snapshot/delta messages with update ids when available."]
    });

    specs.push({
      ...baseSpec(capability, normalized, "trades", "publicTrade", "primary", options),
      id: `bybit-${capability.marketType}-${normalized.symbol}-trades-publicTrade`,
      subscriptionKey: tradeTopic,
      payload: { op: "subscribe", args: [tradeTopic] },
      depth: null,
      updateIntervalMs: null,
      requiresRestBootstrap: false,
      restBootstrapEndpoint: null,
      notes: ["Bybit publicTrade supplies side, price, size, timestamp, and trade id when available."]
    });

    if (includeContext) {
      const tickerTopic = `tickers.${normalized.streamSymbol}`;
      specs.push({
        ...baseSpec(capability, normalized, "ticker", "tickers", "secondary", options),
        id: `bybit-${capability.marketType}-${normalized.symbol}-context-tickers`,
        subscriptionKey: tickerTopic,
        payload: { op: "subscribe", args: [tickerTopic] },
        depth: null,
        updateIntervalMs: null,
        requiresRestBootstrap: false,
        restBootstrapEndpoint: null,
        notes: ["Bybit tickers are tracked as venue context; Phase 6.6 does not normalize them into shared ticker types yet."]
      });
    }
  }

  return specs;
}

function buildBitgetSubscriptions(
  capability: WsVenueCapability,
  symbols: readonly string[],
  options: BuildWsSubscriptionsOptions
): WsSubscriptionSpec[] {
  const includeContext = options.includeContext ?? true;
  const specs: WsSubscriptionSpec[] = [];

  for (const input of symbols) {
    const normalized = normalizeVenueSymbol("bitget", input, capability.marketType);
    const instType = capability.marketType === "spot" ? "SPOT" : "USDT-FUTURES";
    const bookArg = { instType, channel: "books", instId: normalized.streamSymbol };
    const tradeArg = { instType, channel: "trade", instId: normalized.streamSymbol };

    specs.push({
      ...baseSpec(capability, normalized, "book", "books", "primary", options),
      id: `bitget-${capability.marketType}-${normalized.symbol}-book-books`,
      subscriptionKey: `books:${normalized.venueSymbol}`,
      payload: { op: "subscribe", args: [bookArg] },
      depth: null,
      updateIntervalMs: null,
      requiresRestBootstrap: false,
      restBootstrapEndpoint: null,
      notes: ["Bitget books supplies public snapshot/update messages with sequence and checksum fields when available."]
    });

    specs.push({
      ...baseSpec(capability, normalized, "trades", "trade", "primary", options),
      id: `bitget-${capability.marketType}-${normalized.symbol}-trades-trade`,
      subscriptionKey: `trade:${normalized.venueSymbol}`,
      payload: { op: "subscribe", args: [tradeArg] },
      depth: null,
      updateIntervalMs: null,
      requiresRestBootstrap: false,
      restBootstrapEndpoint: null,
      notes: ["Bitget trade supplies public side, price, size, timestamp, and trade id when available."]
    });

    if (includeContext) {
      const tickerArg = { instType, channel: "ticker", instId: normalized.streamSymbol };
      specs.push({
        ...baseSpec(capability, normalized, "ticker", "ticker", "secondary", options),
        id: `bitget-${capability.marketType}-${normalized.symbol}-context-ticker`,
        subscriptionKey: `ticker:${normalized.venueSymbol}`,
        payload: { op: "subscribe", args: [tickerArg] },
        depth: null,
        updateIntervalMs: null,
        requiresRestBootstrap: false,
        restBootstrapEndpoint: null,
        notes: ["Bitget ticker is tracked as venue context; Phase 6.7 does not normalize it into shared ticker types yet."]
      });
    }
  }

  return specs;
}

function buildDeribitSubscriptions(
  capability: WsVenueCapability,
  symbols: readonly string[],
  options: BuildWsSubscriptionsOptions
): WsSubscriptionSpec[] {
  const includeContext = options.includeContext ?? true;
  const specs: WsSubscriptionSpec[] = [];

  for (const input of symbols) {
    const normalized = normalizeVenueSymbol("deribit", input, capability.marketType);
    const bookChannel = `book.${normalized.streamSymbol}.100ms`;
    const tradeChannel = `trades.${normalized.streamSymbol}.100ms`;

    specs.push({
      ...baseSpec(capability, normalized, "book", "book", "primary", options),
      id: `deribit-${capability.marketType}-${normalized.symbol}-book`,
      subscriptionKey: bookChannel,
      payload: { jsonrpc: "2.0", id: `deribit-${normalized.symbol}-book`, method: "public/subscribe", params: { channels: [bookChannel] } },
      depth: null,
      updateIntervalMs: 100,
      requiresRestBootstrap: false,
      restBootstrapEndpoint: null,
      notes: ["Deribit book preserves native instrument naming and records change id fields when available."]
    });

    specs.push({
      ...baseSpec(capability, normalized, "trades", "trades", "primary", options),
      id: `deribit-${capability.marketType}-${normalized.symbol}-trades`,
      subscriptionKey: tradeChannel,
      payload: { jsonrpc: "2.0", id: `deribit-${normalized.symbol}-trades`, method: "public/subscribe", params: { channels: [tradeChannel] } },
      depth: null,
      updateIntervalMs: 100,
      requiresRestBootstrap: false,
      restBootstrapEndpoint: null,
      notes: ["Deribit public trades preserve native instrument names and expose side, price, amount, and trade id when available."]
    });

    if (includeContext) {
      const tickerChannel = `ticker.${normalized.streamSymbol}.100ms`;
      specs.push({
        ...baseSpec(capability, normalized, "ticker", "ticker", "secondary", options),
        id: `deribit-${capability.marketType}-${normalized.symbol}-context-ticker`,
        subscriptionKey: tickerChannel,
        payload: { jsonrpc: "2.0", id: `deribit-${normalized.symbol}-ticker`, method: "public/subscribe", params: { channels: [tickerChannel] } },
        depth: null,
        updateIntervalMs: 100,
        requiresRestBootstrap: false,
        restBootstrapEndpoint: null,
        notes: ["Deribit ticker is tracked as venue context; Phase 6.7 does not normalize it into shared ticker types yet."]
      });
    }
  }

  return specs;
}

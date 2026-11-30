import type { ExchangeName, MarketType, WsVenueCapability } from "@oml/shared";

export const BINANCE_USDM_FUTURES_WS_ROUTES = Object.freeze({
  PUBLIC: "wss://fstream.binance.com/public/ws",
  MARKET: "wss://fstream.binance.com/market/ws",
  PRIVATE: "wss://fstream.binance.com/private/ws"
});

export const BINANCE_USDM_FUTURES_WS_CAPABILITY: WsVenueCapability = {
  exchange: "binance",
  marketType: "perp",
  publicWebSocketEndpoint: BINANCE_USDM_FUTURES_WS_ROUTES.PUBLIC,
  restBaseEndpoint: "https://fapi.binance.com",
  supportsPublicWebSocket: true,
  websocketChannels: {
    book: ["<symbol>@depth@100ms", "<symbol>@depth"],
    trades: ["<symbol>@trade", "<symbol>@aggTrade"],
    ticker: ["<symbol>@ticker"],
    funding: [],
    openInterest: [],
    markPrice: ["<symbol>@markPrice@1s", "<symbol>@markPrice"],
    indexPrice: []
  },
  restFallbackEndpoints: {
    book: ["/fapi/v1/depth?symbol=<symbol>&limit=<limit>"],
    trades: ["/fapi/v1/trades?symbol=<symbol>&limit=<limit>", "/fapi/v1/aggTrades?symbol=<symbol>"],
    ticker: ["/fapi/v1/ticker/24hr?symbol=<symbol>"],
    funding: ["/fapi/v1/fundingRate?symbol=<symbol>&limit=1"],
    openInterest: ["/fapi/v1/openInterest?symbol=<symbol>"],
    markPrice: ["/fapi/v1/premiumIndex?symbol=<symbol>"],
    indexPrice: ["/fapi/v1/premiumIndex?symbol=<symbol>"]
  },
  heartbeat: {
    mode: "server_ping",
    intervalMs: 180_000,
    timeoutMs: 600_000,
    notes: [
      "USD-M futures market streams use public WebSocket ping/pong frames; no credentials or private user data stream are involved.",
      "Connections are expected to reconnect before venue-enforced maximum connection lifetime."
    ]
  },
  sequencing: {
    supportsSequence: true,
    supportsChecksum: false,
    sequenceFields: ["U", "u", "pu"],
    checksumAlgorithm: null,
    gapRecoveryNotes: [
      "Diff depth events require a REST depth snapshot bootstrap.",
      "After bootstrap, event.previousSequence (pu) should match the current local book sequence.",
      "On a sequence break, discard buffered deltas and rebuild from a fresh REST snapshot."
    ]
  },
  limits: {
    connectionLimit: "Venue-documented public WebSocket connection limits apply.",
    subscriptionLimit: "Venue-documented stream and combined-stream limits apply.",
    messageLimit: "Venue-documented incoming message limits apply, including ping/pong and subscription control messages.",
    restRateLimit: "USD-M futures REST request weights apply to bootstrap and recovery calls.",
    notes: [
      "Planner output is static; it does not open sockets or consume request weight.",
      "Phase 6.1 does not implement batching, connection pooling, or live reconnect loops."
    ]
  },
  reconnect: {
    requiresRestSnapshot: true,
    recoveryTriggers: ["sequence_gap", "missed_heartbeat", "stale_book", "crossed_book", "reconnect"],
    recoveryPlan: [
      "Mark affected symbol recovering.",
      "Resubscribe to depth stream and buffer deltas.",
      "Request a bounded REST depth snapshot.",
      "Apply only the first delta chain that aligns with the snapshot sequence."
    ]
  },
  sourceDocs: [
    "https://developers.binance.com/en/docs/catalog/core-trading-derivatives-trading-usd-s-m-futures/api/ws-streams/public",
    "https://developers.binance.com/en/docs/catalog/core-trading-derivatives-trading-usd-s-m-futures/api/ws-streams/market",
    "https://developers.binance.com/docs/derivatives/usds-margined-futures/websocket-market-streams",
    "https://developers.binance.com/docs/derivatives/usds-margined-futures/websocket-market-streams/Diff-Book-Depth-Streams",
    "https://developers.binance.com/docs/derivatives/usds-margined-futures/websocket-market-streams/How-to-manage-a-local-order-book-correctly",
    "https://developers.binance.com/docs/derivatives/usds-margined-futures/websocket-market-streams/Mark-Price-Stream",
    "https://developers.binance.com/docs/derivatives/usds-margined-futures/market-data/rest-api"
  ],
  notes: [
    "Phase 6.1 models Binance USD-M futures public market data only.",
    "Binance USD-M route categories are source-semantic: depth uses PUBLIC while aggregate trades and mark price use MARKET.",
    "The PRIVATE route is documented for completeness but is never selected by this public capability or planner.",
    "Private credentials, balances, positions, orders, fills, and trading flows are out of scope."
  ]
};

export const HYPERLIQUID_PERP_WS_CAPABILITY: WsVenueCapability = {
  exchange: "hyperliquid",
  marketType: "perp",
  publicWebSocketEndpoint: "wss://api.hyperliquid.xyz/ws",
  restBaseEndpoint: "https://api.hyperliquid.xyz",
  supportsPublicWebSocket: true,
  websocketChannels: {
    book: ["l2Book"],
    trades: ["trades"],
    ticker: ["allMids", "activeAssetCtx"],
    funding: ["activeAssetCtx"],
    openInterest: ["activeAssetCtx"],
    markPrice: [],
    indexPrice: []
  },
  restFallbackEndpoints: {
    book: ["/info { type: \"l2Book\", coin: <coin> }"],
    trades: ["/info { type: \"recentTrades\", coin: <coin> }"],
    ticker: ["/info { type: \"allMids\" }", "/info { type: \"metaAndAssetCtxs\" }"],
    funding: ["/info { type: \"metaAndAssetCtxs\" }"],
    openInterest: ["/info { type: \"metaAndAssetCtxs\" }"],
    markPrice: [],
    indexPrice: []
  },
  heartbeat: {
    mode: "json_rpc",
    intervalMs: 50_000,
    timeoutMs: 60_000,
    pingPayload: { method: "ping" },
    expectedPongPayload: { channel: "pong" },
    notes: [
      "Public WebSocket clients should keep the connection warm with documented ping/pong behavior.",
      "Phase 6.1 records the heartbeat contract only; it does not open or maintain a socket."
    ]
  },
  sequencing: {
    supportsSequence: false,
    supportsChecksum: false,
    sequenceFields: [],
    checksumAlgorithm: null,
    gapRecoveryNotes: [
      "l2Book is treated as snapshot-like for this skeleton.",
      "No strict sequence or checksum chain is enforced in Phase 6.1.",
      "Quality snapshots must note weaker gap detection until a later live canary validates recovery behavior."
    ]
  },
  limits: {
    connectionLimit: "Venue-documented public WebSocket connection limits apply.",
    subscriptionLimit: "Venue-documented subscription limits apply.",
    messageLimit: "Venue-documented message limits apply.",
    restRateLimit: "Public info endpoint limits apply to bootstrap and recovery calls.",
    notes: [
      "Planner output is static; it does not open sockets or post to the info endpoint.",
      "Phase 6.1 does not implement long-running WebSocket collection."
    ]
  },
  reconnect: {
    requiresRestSnapshot: false,
    recoveryTriggers: ["missed_heartbeat", "stale_book", "crossed_book", "reconnect"],
    recoveryPlan: [
      "Mark affected symbol recovering.",
      "Resubscribe to l2Book and trades.",
      "Use the next l2Book snapshot-like message to replace local book state.",
      "Optionally validate against the public info endpoint in a later bounded smoke phase."
    ]
  },
  sourceDocs: [
    "https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/websocket/subscriptions",
    "https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/websocket/timeouts-and-heartbeats",
    "https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/info-endpoint/perpetuals"
  ],
  notes: [
    "Phase 6.1 models Hyperliquid public perpetual market data only.",
    "User events, private actions, order placement, and account data are out of scope."
  ]
};

export const OKX_SWAP_WS_CAPABILITY: WsVenueCapability = {
  exchange: "okx",
  marketType: "perp",
  publicWebSocketEndpoint: "wss://ws.okx.com:8443/ws/v5/public",
  restBaseEndpoint: "https://www.okx.com",
  supportsPublicWebSocket: true,
  websocketChannels: {
    book: ["books", "books5"],
    trades: ["trades"],
    ticker: ["tickers"],
    funding: ["funding-rate"],
    openInterest: ["open-interest"],
    markPrice: ["mark-price"],
    indexPrice: ["index-tickers"]
  },
  restFallbackEndpoints: {
    book: ["/api/v5/market/books?instId=<instId>"],
    trades: ["/api/v5/market/trades?instId=<instId>"],
    ticker: ["/api/v5/market/ticker?instId=<instId>"],
    funding: ["/api/v5/public/funding-rate?instId=<instId>"],
    openInterest: ["/api/v5/public/open-interest?instId=<instId>"],
    markPrice: ["/api/v5/public/mark-price?instId=<instId>"],
    indexPrice: ["/api/v5/market/index-tickers?instId=<instId>"]
  },
  heartbeat: {
    mode: "client_ping",
    intervalMs: 25_000,
    timeoutMs: 30_000,
    pingPayload: "ping",
    expectedPongPayload: "pong",
    notes: [
      "Public WebSocket clients may keep the session warm with app-level ping/pong messages.",
      "Phase 6.6 bounded smoke is short and does not introduce a reconnecting collector."
    ]
  },
  sequencing: {
    supportsSequence: true,
    supportsChecksum: false,
    sequenceFields: ["seqId", "prevSeqId"],
    checksumAlgorithm: null,
    gapRecoveryNotes: [
      "Checksum remains descriptive and deprecated when present.",
      "JSON books integrity is established through seqId/prevSeqId.",
      "No CRC verification is performed or expected."
    ]
  },
  limits: {
    connectionLimit: "Venue-documented public WebSocket connection limits apply.",
    subscriptionLimit: "Venue-documented subscription limits apply.",
    messageLimit: "Venue-documented incoming message limits apply.",
    restRateLimit: "Public REST limits apply only to future fallback or recovery paths.",
    notes: [
      "Phase 6.6 live smoke uses WebSocket-only OKX public market data.",
      "No private or trading surfaces are part of this capability."
    ]
  },
  reconnect: {
    requiresRestSnapshot: false,
    recoveryTriggers: ["sequence_gap", "missed_heartbeat", "stale_book", "crossed_book", "reconnect"],
    recoveryPlan: [
      "Mark affected symbol recovering.",
      "Resubscribe to books and trades.",
      "Use a fresh public WebSocket snapshot/update chain before restoring confidence.",
      "Add bounded public REST validation only in a later recovery phase if needed."
    ]
  },
  sourceDocs: [
    "https://www.okx.com/docs-v5/en/",
    "https://www.okx.com/docs-v5/en/#websocket-api-public-channel-order-book-channel",
    "https://www.okx.com/docs-v5/en/#websocket-api-public-channel-trades-channel",
    "https://www.okx.com/docs-v5/en/#websocket-api-public-channel-tickers-channel"
  ],
  notes: [
    "Phase 6.6 models OKX public swap market data only.",
    "Private credentials, account data, orders, balances, positions, fills, and trading flows are out of scope."
  ]
};

export const BYBIT_LINEAR_WS_CAPABILITY: WsVenueCapability = {
  exchange: "bybit",
  marketType: "perp",
  publicWebSocketEndpoint: "wss://stream.bybit.com/v5/public/linear",
  restBaseEndpoint: "https://api.bybit.com",
  supportsPublicWebSocket: true,
  websocketChannels: {
    book: ["orderbook.50.<symbol>", "orderbook.1.<symbol>"],
    trades: ["publicTrade.<symbol>"],
    ticker: ["tickers.<symbol>"],
    funding: ["tickers.<symbol>"],
    openInterest: ["tickers.<symbol>"],
    markPrice: ["tickers.<symbol>"],
    indexPrice: ["tickers.<symbol>"]
  },
  restFallbackEndpoints: {
    book: ["/v5/market/orderbook?category=linear&symbol=<symbol>&limit=<limit>"],
    trades: ["/v5/market/recent-trade?category=linear&symbol=<symbol>"],
    ticker: ["/v5/market/tickers?category=linear&symbol=<symbol>"],
    funding: ["/v5/market/funding/history?category=linear&symbol=<symbol>"],
    openInterest: ["/v5/market/open-interest?category=linear&symbol=<symbol>"],
    markPrice: ["/v5/market/tickers?category=linear&symbol=<symbol>"],
    indexPrice: ["/v5/market/tickers?category=linear&symbol=<symbol>"]
  },
  heartbeat: {
    mode: "client_ping",
    intervalMs: 20_000,
    timeoutMs: 30_000,
    pingPayload: { op: "ping" },
    expectedPongPayload: { op: "pong" },
    notes: [
      "Public WebSocket clients may send ping messages and receive pong responses.",
      "Phase 6.6 bounded smoke is short and does not introduce a reconnecting collector."
    ]
  },
  sequencing: {
    supportsSequence: true,
    supportsChecksum: false,
    sequenceFields: ["u", "seq", "cts"],
    checksumAlgorithm: null,
    gapRecoveryNotes: [
      "The bounded smoke records orderbook update ids and cross sequence fields when present.",
      "Phase 6.6 does not implement strict Bybit sequence recovery.",
      "A later canary can add venue-specific recovery before promotion."
    ]
  },
  limits: {
    connectionLimit: "Venue-documented public WebSocket connection limits apply.",
    subscriptionLimit: "Venue-documented subscription limits apply.",
    messageLimit: "Venue-documented incoming message limits apply.",
    restRateLimit: "Public REST limits apply only to future fallback or recovery paths.",
    notes: [
      "Phase 6.6 live smoke uses WebSocket-only Bybit public market data.",
      "No private or trading surfaces are part of this capability."
    ]
  },
  reconnect: {
    requiresRestSnapshot: false,
    recoveryTriggers: ["sequence_gap", "missed_heartbeat", "stale_book", "crossed_book", "reconnect"],
    recoveryPlan: [
      "Mark affected symbol recovering.",
      "Resubscribe to orderbook and publicTrade.",
      "Use the next public orderbook snapshot before restoring confidence.",
      "Add bounded public REST validation only in a later recovery phase if needed."
    ]
  },
  sourceDocs: [
    "https://bybit-exchange.github.io/docs/v5/ws/connect",
    "https://bybit-exchange.github.io/docs/v5/websocket/public/orderbook",
    "https://bybit-exchange.github.io/docs/v5/websocket/public/trade",
    "https://bybit-exchange.github.io/docs/v5/websocket/public/ticker"
  ],
  notes: [
    "Phase 6.6 models Bybit public linear perpetual market data only.",
    "Private credentials, account data, orders, balances, positions, fills, and trading flows are out of scope."
  ]
};

export const BITGET_USDT_FUTURES_WS_CAPABILITY: WsVenueCapability = {
  exchange: "bitget",
  marketType: "perp",
  publicWebSocketEndpoint: "wss://ws.bitget.com/v2/ws/public",
  restBaseEndpoint: "https://api.bitget.com",
  supportsPublicWebSocket: true,
  websocketChannels: {
    book: ["books", "books5", "books15"],
    trades: ["trade"],
    ticker: ["ticker"],
    funding: ["ticker"],
    openInterest: ["ticker"],
    markPrice: ["ticker"],
    indexPrice: ["ticker"]
  },
  restFallbackEndpoints: {
    book: ["/api/v2/mix/market/merge-depth?productType=USDT-FUTURES&symbol=<symbol>"],
    trades: ["/api/v2/mix/market/fills?productType=USDT-FUTURES&symbol=<symbol>"],
    ticker: ["/api/v2/mix/market/ticker?productType=USDT-FUTURES&symbol=<symbol>"],
    funding: ["/api/v2/mix/market/current-fund-rate?productType=USDT-FUTURES&symbol=<symbol>"],
    openInterest: ["/api/v2/mix/market/open-interest?productType=USDT-FUTURES&symbol=<symbol>"],
    markPrice: ["/api/v2/mix/market/symbol-price?productType=USDT-FUTURES&symbol=<symbol>"],
    indexPrice: ["/api/v2/mix/market/symbol-price?productType=USDT-FUTURES&symbol=<symbol>"]
  },
  heartbeat: {
    mode: "client_ping",
    intervalMs: 30_000,
    timeoutMs: 120_000,
    pingPayload: "ping",
    expectedPongPayload: "pong",
    notes: [
      "Public WebSocket clients may keep the session warm with app-level ping/pong messages.",
      "Phase 6.7 bounded smoke is short and does not introduce a reconnecting collector."
    ]
  },
  sequencing: {
    supportsSequence: true,
    supportsChecksum: true,
    sequenceFields: ["seq", "checksum", "ts"],
    checksumAlgorithm: "crc32",
    gapRecoveryNotes: [
      "The bounded smoke records sequence and checksum fields when present.",
      "Phase 6.7 does not implement Bitget CRC32 verification or automated recovery.",
      "A later canary can add venue-specific checksum strategy before promotion."
    ]
  },
  limits: {
    connectionLimit: "Venue-documented public WebSocket connection limits apply.",
    subscriptionLimit: "Venue-documented subscription limits apply.",
    messageLimit: "Venue-documented incoming message limits apply.",
    restRateLimit: "Public REST limits apply only to future fallback or recovery paths.",
    notes: [
      "Phase 6.7 live smoke uses WebSocket-only Bitget public market data.",
      "No private or trading surfaces are part of this capability."
    ]
  },
  reconnect: {
    requiresRestSnapshot: false,
    recoveryTriggers: ["sequence_gap", "checksum_failure", "missed_heartbeat", "stale_book", "crossed_book", "reconnect"],
    recoveryPlan: [
      "Mark affected symbol recovering.",
      "Resubscribe to books and trade.",
      "Use a fresh public WebSocket snapshot/update chain before restoring confidence.",
      "Add bounded public REST validation only in a later recovery phase if needed."
    ]
  },
  sourceDocs: [
    "https://www.bitget.com/api-doc/common/websocket-intro",
    "https://www.bitget.com/api-doc/contract/websocket/public/Order-Book-Channel",
    "https://www.bitget.com/api-doc/contract/websocket/public/Trade-Channel",
    "https://www.bitget.com/api-doc/contract/websocket/public/Tickers-Channel"
  ],
  notes: [
    "Phase 6.7 models Bitget public USDT futures market data only.",
    "Private credentials, account data, orders, balances, positions, fills, and trading flows are out of scope."
  ]
};

export const DERIBIT_HEARTBEAT_INTERVAL_SECONDS = 60;

export const DERIBIT_PERP_WS_CAPABILITY: WsVenueCapability = {
  exchange: "deribit",
  marketType: "perp",
  publicWebSocketEndpoint: "wss://www.deribit.com/ws/api/v2",
  restBaseEndpoint: "https://www.deribit.com",
  supportsPublicWebSocket: true,
  websocketChannels: {
    book: ["book.<instrument_name>.100ms"],
    trades: ["trades.<instrument_name>.100ms"],
    ticker: ["ticker.<instrument_name>.100ms"],
    funding: [],
    openInterest: ["ticker.<instrument_name>.100ms"],
    markPrice: ["ticker.<instrument_name>.100ms"],
    indexPrice: ["ticker.<instrument_name>.100ms"]
  },
  restFallbackEndpoints: {
    book: ["/api/v2/public/get_order_book?instrument_name=<instrument_name>"],
    trades: ["/api/v2/public/get_last_trades_by_instrument?instrument_name=<instrument_name>"],
    ticker: ["/api/v2/public/ticker?instrument_name=<instrument_name>"],
    funding: [],
    openInterest: ["/api/v2/public/ticker?instrument_name=<instrument_name>"],
    markPrice: ["/api/v2/public/ticker?instrument_name=<instrument_name>"],
    indexPrice: ["/api/v2/public/ticker?instrument_name=<instrument_name>"]
  },
  heartbeat: {
    mode: "json_rpc",
    intervalMs: DERIBIT_HEARTBEAT_INTERVAL_SECONDS * 1_000,
    timeoutMs: null,
    notes: [
      "Each WebSocket cycle enables Deribit's server-managed heartbeat with public/set_heartbeat after subscriptions.",
      "Only server test_request notifications trigger public/test; no client timer or local heartbeat watchdog is used."
    ]
  },
  sequencing: {
    supportsSequence: true,
    supportsChecksum: false,
    sequenceFields: ["change_id", "prev_change_id"],
    checksumAlgorithm: null,
    gapRecoveryNotes: [
      "The bounded smoke records change id fields when present.",
      "Phase 6.7 does not implement strict Deribit change-id recovery or REST repair.",
      "A later canary can add venue-specific recovery before promotion."
    ]
  },
  limits: {
    connectionLimit: "Venue-documented public WebSocket connection limits apply.",
    subscriptionLimit: "Venue-documented subscription limits apply.",
    messageLimit: "Venue-documented JSON-RPC and subscription limits apply.",
    restRateLimit: "Public REST limits apply only to future fallback or recovery paths.",
    notes: [
      "Phase 6.7 live smoke uses WebSocket-only Deribit public market data.",
      "No private or trading surfaces are part of this capability."
    ]
  },
  reconnect: {
    requiresRestSnapshot: false,
    recoveryTriggers: ["sequence_gap", "missed_heartbeat", "stale_book", "crossed_book", "reconnect"],
    recoveryPlan: [
      "Mark affected symbol recovering.",
      "Resubscribe to book and trades channels.",
      "Use a fresh public WebSocket book snapshot/change chain before restoring confidence.",
      "Add bounded public REST validation only in a later recovery phase if needed."
    ]
  },
  sourceDocs: [
    "https://docs.deribit.com/articles/json-rpc-overview",
    "https://docs.deribit.com/api-reference/supporting/public-test",
    "https://docs.deribit.com/articles/notifications",
    "https://docs.deribit.com/api-reference/subscription-management/public-subscribe.md",
    "https://docs.deribit.com/subscriptions/orderbook/bookinstrument_namegroupdepthinterval.md",
    "https://docs.deribit.com/subscriptions/trades/tradesinstrument_nameinterval.md"
  ],
  notes: [
    "Phase 6.7 models Deribit public derivative market data for BTC and ETH perpetual-style instruments.",
    "Canonical project symbols stay USDT-style, while venueSymbol preserves native Deribit instrument names such as BTC-PERPETUAL.",
    "Private credentials, account data, orders, balances, positions, fills, and trading flows are out of scope."
  ]
};

export const BINANCE_SPOT_WS_CAPABILITY: WsVenueCapability = {
  ...BINANCE_USDM_FUTURES_WS_CAPABILITY,
  marketType: "spot",
  publicWebSocketEndpoint: "wss://stream.binance.com:9443/ws",
  restBaseEndpoint: "https://api.binance.com",
  websocketChannels: { book: ["<symbol>@depth@100ms", "<symbol>@depth"], trades: ["<symbol>@aggTrade", "<symbol>@trade"], ticker: ["<symbol>@ticker"], funding: [], openInterest: [], markPrice: [], indexPrice: [] },
  restFallbackEndpoints: { book: ["/api/v3/depth?symbol=<symbol>&limit=<limit>"], trades: ["/api/v3/aggTrades?symbol=<symbol>"], ticker: ["/api/v3/ticker/24hr?symbol=<symbol>"], funding: [], openInterest: [], markPrice: [], indexPrice: [] },
  sourceDocs: ["https://developers.binance.com/docs/binance-spot-api-docs/web-socket-streams"],
  notes: ["Official Binance Spot aggregate trades for direct BTCUSDT and ETHUSDT only."]
};

export const OKX_SPOT_WS_CAPABILITY: WsVenueCapability = {
  ...OKX_SWAP_WS_CAPABILITY,
  marketType: "spot",
  websocketChannels: { ...OKX_SWAP_WS_CAPABILITY.websocketChannels, funding: [], openInterest: [], markPrice: [], indexPrice: [] },
  restFallbackEndpoints: { ...OKX_SWAP_WS_CAPABILITY.restFallbackEndpoints, funding: [], openInterest: [], markPrice: [], indexPrice: [] },
  sourceDocs: ["https://www.okx.com/docs-v5/en/#websocket-api-public-channel-trades-channel"],
  notes: ["Official OKX Spot trades for direct BTC-USDT and ETH-USDT instruments only."]
};

export const BYBIT_SPOT_WS_CAPABILITY: WsVenueCapability = {
  ...BYBIT_LINEAR_WS_CAPABILITY,
  marketType: "spot",
  publicWebSocketEndpoint: "wss://stream.bybit.com/v5/public/spot",
  websocketChannels: { ...BYBIT_LINEAR_WS_CAPABILITY.websocketChannels, funding: [], openInterest: [], markPrice: [], indexPrice: [] },
  restFallbackEndpoints: { book: ["/v5/market/orderbook?category=spot&symbol=<symbol>&limit=<limit>"], trades: ["/v5/market/recent-trade?category=spot&symbol=<symbol>"], ticker: ["/v5/market/tickers?category=spot&symbol=<symbol>"], funding: [], openInterest: [], markPrice: [], indexPrice: [] },
  sourceDocs: ["https://bybit-exchange.github.io/docs/v5/ws/connect", "https://bybit-exchange.github.io/docs/v5/websocket/public/trade"],
  notes: ["Official Bybit Spot publicTrade data for direct BTCUSDT and ETHUSDT only."]
};

export const BITGET_SPOT_WS_CAPABILITY: WsVenueCapability = {
  ...BITGET_USDT_FUTURES_WS_CAPABILITY,
  marketType: "spot",
  websocketChannels: { ...BITGET_USDT_FUTURES_WS_CAPABILITY.websocketChannels, funding: [], openInterest: [], markPrice: [], indexPrice: [] },
  restFallbackEndpoints: { book: ["/api/v2/spot/market/orderbook?symbol=<symbol>"], trades: ["/api/v2/spot/market/fills?symbol=<symbol>"], ticker: ["/api/v2/spot/market/tickers?symbol=<symbol>"], funding: [], openInterest: [], markPrice: [], indexPrice: [] },
  sourceDocs: ["https://www.bitget.com/api-doc/spot/websocket/public/Trades-Channel"],
  notes: ["Official Bitget Spot trade data for direct BTCUSDT and ETHUSDT only."]
};

export const DERIBIT_SPOT_WS_CAPABILITY: WsVenueCapability = {
  ...DERIBIT_PERP_WS_CAPABILITY,
  marketType: "spot",
  websocketChannels: { ...DERIBIT_PERP_WS_CAPABILITY.websocketChannels, funding: [], openInterest: [], markPrice: [], indexPrice: [] },
  restFallbackEndpoints: { ...DERIBIT_PERP_WS_CAPABILITY.restFallbackEndpoints, funding: [], openInterest: [], markPrice: [], indexPrice: [] },
  sourceDocs: ["https://docs.deribit.com/api-reference/market-data/public-get_instruments", "https://docs.deribit.com/subscriptions/trades/tradesinstrument_nameinterval.md"],
  notes: ["Official Deribit Spot trades for direct BTC_USDT and ETH_USDT instruments only."]
};

export const WS_VENUE_CAPABILITIES = [
  BINANCE_USDM_FUTURES_WS_CAPABILITY,
  BINANCE_SPOT_WS_CAPABILITY,
  HYPERLIQUID_PERP_WS_CAPABILITY,
  OKX_SWAP_WS_CAPABILITY,
  OKX_SPOT_WS_CAPABILITY,
  BYBIT_LINEAR_WS_CAPABILITY,
  BYBIT_SPOT_WS_CAPABILITY,
  BITGET_USDT_FUTURES_WS_CAPABILITY,
  BITGET_SPOT_WS_CAPABILITY,
  DERIBIT_PERP_WS_CAPABILITY,
  DERIBIT_SPOT_WS_CAPABILITY
] as const;

export function getWsVenueCapability(exchange: ExchangeName, marketType: MarketType = "perp") {
  return WS_VENUE_CAPABILITIES.find((capability) => capability.exchange === exchange && capability.marketType === marketType) ?? null;
}

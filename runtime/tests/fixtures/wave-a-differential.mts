// Offline oracle: the production reconstructor and persistence encoder, unchanged.
import { createHash } from "node:crypto";
import { frameFromWorker } from "../../src/l2-capture.js";
import { makeControl, makeCheckpoint } from "../../src/l2-persistence.js";
import { BinanceL2Reconstructor, OkxL2Reconstructor, BybitL2Reconstructor } from "../../../workstation/apps/collector/src/ws/l2/reconstructors.js";
import { normalizeBinanceDepth, normalizeBinanceSnapshot, normalizeOkxBook, normalizeBybitBook } from "../../../workstation/apps/collector/src/ws/l2/normalizers.js";

const delta = (U = 10, u = 11, pu = 9) => ({ e: "depthUpdate", s: "BTCUSDT", E: 1000, U, u, pu, b: [["101", "1"]], a: [] });
const snapshot = { lastUpdateId: 10, bids: [["100", "1"]], asks: [["102", "1"]] };
const okx = (action: string, seqId: number, prevSeqId: number, bid = "100") => ({ arg: { channel: "books", instId: "BTC-USDT-SWAP" }, action, data: [{ ts: "1000", seqId, prevSeqId, bids: [[bid, "1"]], asks: [["102", "1"]] }] });
const bybit = (type: string, u: number, seq: number, bid = "100") => ({ topic: "orderbook.50.BTCUSDT", type, ts: 1000, data: { s: "BTCUSDT", u, seq, b: [[bid, "1"]], a: [["102", "1"]] } });
const cases: any[] = [
  ["D1", "binance", ["BOOTSTRAP_START", delta(), snapshot, "BOOTSTRAP_COMPLETE"]],
  ["D2", "binance", ["BOOTSTRAP_START", delta(7, 8, 6), delta(), snapshot, "BOOTSTRAP_COMPLETE"]],
  ["D3", "binance", ["BOOTSTRAP_START", delta(11, 12, 10), snapshot, "BOOTSTRAP_START", delta(10, 10, 9), snapshot, delta(11, 12, 10)]],
  ["D4", "binance", ["BOOTSTRAP_START", delta(), snapshot, "DISCONNECT", "NEW_CYCLE", "BOOTSTRAP_START", delta(), snapshot]],
  ["D5", "okx", [okx("snapshot", 10, -1), okx("update", 11, 10, "101"), "DISCONNECT", okx("update", 12, 11), "NEW_CYCLE", okx("snapshot", 20, -1), okx("update", 21, 20, "101"), okx("update", 23, 19)]],
  ["D6", "bybit", [bybit("snapshot", 10, 10), bybit("delta", 11, 11, "101"), "DISCONNECT", bybit("delta", 12, 12), "NEW_CYCLE", bybit("snapshot", 1, 20), bybit("delta", 2, 21, "101"), bybit("delta", 2, 22)]]
];
console.log(JSON.stringify(cases.map(([name, venue, inputs]) => {
  const kernel: any = venue === "binance" ? new BinanceL2Reconstructor() : venue === "okx" ? new OkxL2Reconstructor() : new BybitL2Reconstructor();
  const records: any[] = [], expected: any[] = [], decisions: any[] = [], checkpoints: any[] = [];
  let cycle = "c1", ordinal = 0;
  for (const input of inputs) {
    if (input === "NEW_CYCLE") { cycle = "c2"; continue; }
    const at = 1000 + ++ordinal, before = kernel.book.trust;
    let result: any;
    if (typeof input === "string") {
      if (input === "BOOTSTRAP_START") { kernel.startBootstrap(cycle); result = { accepted: true, reason: null }; }
      else if (input === "DISCONNECT") result = kernel.disconnect();
      else result = { accepted: true, reason: null };
      records.push(makeControl({ venue, market_type: "perpetual", symbol: "BTCUSDT", venue_symbol: venue === "okx" ? "BTC-USDT-SWAP" : "BTCUSDT", cycle_id: cycle, stream_ordinal: String(ordinal), event_type: input, observed_time: at, reason_code: null, related_source_frame_id: null, applied_through_source_frame_id: null }));
    } else {
      const options = { cycleId: cycle, receivedTime: String(at), availableTime: String(at), localFrameOrdinal: String(ordinal) };
      const normalizer = venue === "binance" ? ("lastUpdateId" in input ? normalizeBinanceSnapshot : normalizeBinanceDepth) : venue === "okx" ? normalizeOkxBook : normalizeBybitBook;
      const fact = normalizer(JSON.stringify(input), options);
      records.push(frameFromWorker(fact as any, String(ordinal)));
      result = venue === "binance" ? (fact.eventType === "snapshot" ? kernel.bootstrap(fact) : kernel.pushDelta(fact)) : kernel.apply(fact);
    }
    const view = kernel.book.view();
    const source = records.at(-1);
    if (view && source.schema_version === "exact-l2-frame-v1") {
      const native = view.latestNativeIntegrity;
      checkpoints.push(makeCheckpoint({ venue, market_type: "perpetual", symbol: "BTCUSDT", venue_symbol: view.venueSymbol, cycle_id: cycle,
        checkpoint_time: Number(view.latestAvailableTime), source_frame_id: source.source_frame_id, source_fact_content_hash: source.fact_content_hash,
        source_stream_ordinal: source.stream_ordinal, latest_received_time: Number(view.latestReceivedTime), latest_available_time: Number(view.latestAvailableTime),
        native_sequence_watermark: native.finalUpdateId ?? native.lastUpdateId ?? native.seqId ?? native.updateId,
        bid_prices: view.bids.map((l: any) => l.priceText), bid_sizes: view.bids.map((l: any) => l.sizeText),
        ask_prices: view.asks.map((l: any) => l.priceText), ask_sizes: view.asks.map((l: any) => l.sizeText) }, "LIVE"));
    }
    expected.push(view ? { available_time: at, best_bid: view.bestBid.priceText, best_ask: view.bestAsk.priceText } : null);
    decisions.push({ accepted: result.accepted, reason: result.reason, trustBefore: before, trustAfter: kernel.book.trust,
      book_hash: view ? createHash("sha256").update(JSON.stringify([view.bids.map((x: any) => [x.priceText, x.sizeText]), view.asks.map((x: any) => [x.priceText, x.sizeText])])).digest("hex") : null });
  }
  return { name, venue, venue_symbol: venue === "okx" ? "BTC-USDT-SWAP" : "BTCUSDT", records, expected, decisions, checkpoints };
})));

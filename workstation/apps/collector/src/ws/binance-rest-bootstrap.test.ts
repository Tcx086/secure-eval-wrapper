import { describe, expect, it } from "vitest";
import { LocalOrderBookBuilder } from "./order-book-builder";
import {
  applyBinanceRestSnapshotAndBufferedDeltas,
  bufferBinanceDepthDelta,
  createBinanceBootstrapBookState,
  normalizeBinanceRestDepthSnapshot
} from "./binance-rest-bootstrap";
import { normalizeBinanceDepthUpdate } from "./binance-normalizer";

const receivedAt = "2026-06-28T12:00:00.000Z";

describe("Binance REST bootstrap alignment", () => {
  it("normalizes a REST depth snapshot as a bootstrap book snapshot", () => {
    const snapshot = normalizeBinanceRestDepthSnapshot(restSnapshot(), { symbol: "BTC", receivedAt });

    expect(snapshot).toMatchObject({
      exchange: "binance",
      marketType: "perp",
      symbol: "BTCUSDT",
      venueSymbol: "BTCUSDT",
      source: "rest",
      eventType: "snapshot",
      sequence: 100,
      isBootstrap: true
    });
    expect(snapshot.bids).toEqual([{ price: 50000, size: 1 }]);
    expect(snapshot.asks).toEqual([{ price: 50001, size: 1 }]);
  });

  it("applies snapshot then first buffered delta covering lastUpdateId + 1", () => {
    const builder = new LocalOrderBookBuilder({ freshnessBudgetMs: 10_000 });
    const state = createBinanceBootstrapBookState({
      symbol: "BTCUSDT",
      venueSymbol: "BTCUSDT",
      restEndpoint: "https://fapi.binance.com/fapi/v1/depth?symbol=BTCUSDT&limit=1000"
    });
    const delta = normalizeBinanceDepthUpdate(
      {
        e: "depthUpdate",
        E: Date.parse("2026-06-28T12:00:00.100Z"),
        T: Date.parse("2026-06-28T12:00:00.100Z"),
        s: "BTCUSDT",
        U: 101,
        u: 105,
        pu: 99,
        b: [["50000.50", "2"]],
        a: [["50001.50", "3"]]
      },
      { receivedAt: "2026-06-28T12:00:00.100Z" }
    );
    bufferBinanceDepthDelta(state, delta);

    const result = applyBinanceRestSnapshotAndBufferedDeltas(state, normalizeBinanceRestDepthSnapshot(restSnapshot(), { symbol: "BTC", receivedAt }), (event) =>
      builder.apply(event, { nowMs: Date.parse(event.receivedAt) })
    );

    const finalQuality = builder.snapshotFor("binance", "perp", "BTCUSDT", { nowMs: Date.parse("2026-06-28T12:00:00.200Z") });
    expect(result).toMatchObject({ appliedDeltas: 1, droppedDeltas: 0, alignmentFailed: false });
    expect(state.aligned).toBe(true);
    expect(finalQuality.status).toBe("healthy");
    expect(finalQuality.sequence).toBe(105);
    expect(finalQuality.previousSequence).toBe(100);
    expect(finalQuality.lastRestSnapshotAt).toBe(receivedAt);
  });
});

function restSnapshot() {
  return {
    lastUpdateId: 100,
    bids: [["50000.00", "1"]],
    asks: [["50001.00", "1"]]
  };
}

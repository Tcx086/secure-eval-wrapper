import { describe, expect, it } from "vitest";
import type { NormalizedBookEvent } from "@oml/shared";
import { LocalOrderBookBuilder } from "./order-book-builder";

const eventTime = "2026-06-28T12:00:00.000Z";
const receivedAt = "2026-06-28T12:00:00.100Z";
const nowMs = Date.parse("2026-06-28T12:00:01.000Z");

function bookEvent(overrides: Partial<NormalizedBookEvent> = {}): NormalizedBookEvent {
  return {
    exchange: "binance",
    marketType: "perp",
    symbol: "BTCUSDT",
    venueSymbol: "BTCUSDT",
    source: "websocket",
    eventType: "snapshot",
    timestamp: eventTime,
    receivedAt,
    bids: [{ price: 100, size: 1 }],
    asks: [{ price: 101, size: 1 }],
    firstSequence: null,
    sequence: 100,
    previousSequence: null,
    checksum: null,
    rawChannel: "depth",
    isBootstrap: true,
    isRecovery: false,
    ...overrides
  };
}

describe("local order book builder", () => {
  it("applies a snapshot atomically", () => {
    const builder = new LocalOrderBookBuilder({ nowMs });
    const quality = builder.apply(bookEvent());

    expect(quality.status).toBe("healthy");
    expect(quality.bestBid).toBe(100);
    expect(quality.bestAsk).toBe(101);
    expect(quality.midPrice).toBe(100.5);
    expect(quality.bidLevels).toBe(1);
    expect(quality.askLevels).toBe(1);
  });

  it("applies delta updates and keeps sorted best levels", () => {
    const builder = new LocalOrderBookBuilder({ nowMs });
    builder.apply(bookEvent());
    const quality = builder.apply(
      bookEvent({
        eventType: "delta",
        bids: [{ price: 100.5, size: 2 }],
        asks: [{ price: 101.5, size: 3 }],
        firstSequence: 101,
        previousSequence: 100,
        sequence: 101,
        isBootstrap: false
      })
    );

    expect(quality.status).toBe("healthy");
    expect(quality.bestBid).toBe(100.5);
    expect(quality.bestAsk).toBe(101);
    expect(quality.bidLevels).toBe(2);
    expect(quality.askLevels).toBe(2);
  });

  it("deletes a level when size is zero", () => {
    const builder = new LocalOrderBookBuilder({ nowMs });
    builder.apply(bookEvent());
    const quality = builder.apply(
      bookEvent({
        eventType: "delta",
        bids: [{ price: 100, size: 0 }],
        asks: [],
        firstSequence: 101,
        previousSequence: 100,
        sequence: 101,
        isBootstrap: false
      })
    );

    expect(quality.status).toBe("degraded");
    expect(quality.bestBid).toBeNull();
    expect(quality.reasonCodes).toContain("missing_bids");
    expect(quality.reasonCodes).toContain("empty_book_side");
  });

  it("detects crossed books", () => {
    const builder = new LocalOrderBookBuilder({ nowMs });
    const quality = builder.apply(bookEvent({ bids: [{ price: 102, size: 1 }], asks: [{ price: 101, size: 1 }] }));

    expect(quality.status).toBe("degraded");
    expect(quality.crossedBook).toBe(true);
    expect(quality.reasonCodes).toContain("crossed_book");
  });

  it("detects stale books", () => {
    const builder = new LocalOrderBookBuilder({ freshnessBudgetMs: 500, nowMs });
    const quality = builder.apply(bookEvent());

    expect(quality.status).toBe("stale");
    expect(quality.reasonCodes).toContain("stale_book");
  });

  it("drops Binance sequence-gap deltas without mutating an established book", () => {
    const builder = new LocalOrderBookBuilder({ nowMs });
    builder.apply(bookEvent());
    const healthy = builder.apply(
      bookEvent({
        eventType: "delta",
        timestamp: "2026-06-28T12:00:00.250Z",
        bids: [{ price: 100.5, size: 2 }],
        asks: [{ price: 101.5, size: 3 }],
        firstSequence: 101,
        previousSequence: 100,
        sequence: 101,
        isBootstrap: false
      })
    );
    const quality = builder.apply(
      bookEvent({
        eventType: "delta",
        timestamp: "2026-06-28T12:00:00.500Z",
        receivedAt: "2026-06-28T12:00:00.600Z",
        bids: [{ price: 120, size: 2 }],
        asks: [{ price: 99, size: 3 }],
        firstSequence: 102,
        previousSequence: 98,
        sequence: 102,
        isBootstrap: false
      })
    );

    expect(healthy.status).toBe("healthy");
    expect(healthy.bestBid).toBe(100.5);
    expect(healthy.bestAsk).toBe(101);
    expect(quality.status).toBe("recovering");
    expect(quality.bestBid).toBe(100.5);
    expect(quality.bestAsk).toBe(101);
    expect(quality.sequence).toBe(101);
    expect(quality.previousSequence).toBe(100);
    expect(quality.lastEventAt).toBe("2026-06-28T12:00:00.250Z");
    expect(quality.lastRecoveryAt).toBe("2026-06-28T12:00:00.600Z");
    expect(quality.sequenceGap).toBe(true);
    expect(quality.droppedEventCount).toBe(1);
    expect(quality.recoveryCount).toBe(1);
    expect(quality.reasonCodes).toContain("sequence_gap");
  });

  it("increments droppedEventCount for invalid levels", () => {
    const builder = new LocalOrderBookBuilder({ nowMs });
    const quality = builder.apply(
      bookEvent({
        bids: [{ price: Number.NaN, size: 1 } as NormalizedBookEvent["bids"][number]],
        asks: [{ price: 101, size: 1 }]
      })
    );

    expect(quality.status).toBe("degraded");
    expect(quality.droppedEventCount).toBe(1);
    expect(quality.reasonCodes).toContain("invalid_level");
    expect(quality.reasonCodes).toContain("empty_book_side");
  });

  it("caps retained bid and ask levels", () => {
    const builder = new LocalOrderBookBuilder({ maxLevels: 2, nowMs });
    const quality = builder.apply(
      bookEvent({
        bids: [
          { price: 100, size: 1 },
          { price: 99, size: 1 },
          { price: 101, size: 1 }
        ],
        asks: [
          { price: 104, size: 1 },
          { price: 102, size: 1 },
          { price: 103, size: 1 }
        ]
      })
    );

    expect(quality.status).toBe("healthy");
    expect(quality.bestBid).toBe(101);
    expect(quality.bestAsk).toBe(102);
    expect(quality.bidLevels).toBe(2);
    expect(quality.askLevels).toBe(2);
  });

  it("resets sequence gap recovery state on a fresh snapshot", () => {
    const builder = new LocalOrderBookBuilder({ nowMs });
    builder.apply(bookEvent());
    const recovering = builder.apply(
      bookEvent({
        eventType: "delta",
        bids: [{ price: 100.5, size: 2 }],
        asks: [],
        firstSequence: 102,
        previousSequence: 98,
        sequence: 102,
        isBootstrap: false
      })
    );
    const quality = builder.apply(
      bookEvent({
        eventType: "snapshot",
        bids: [{ price: 100.25, size: 1 }],
        asks: [{ price: 101.25, size: 1 }],
        sequence: 200,
        previousSequence: null,
        isBootstrap: true
      })
    );

    expect(recovering.status).toBe("recovering");
    expect(recovering.droppedEventCount).toBe(1);
    expect(quality.status).toBe("healthy");
    expect(quality.sequenceGap).toBe(false);
    expect(quality.reasonCodes).not.toContain("sequence_gap");
    expect(quality.recoveryCount).toBe(1);
    expect(quality.droppedEventCount).toBe(1);
  });

  it("reports unavailable before state and degraded after an empty-side snapshot", () => {
    const builder = new LocalOrderBookBuilder({ nowMs });
    const unavailable = builder.snapshotFor("binance", "perp", "BTCUSDT");
    const quality = builder.apply(bookEvent({ bids: [], asks: [] }));

    expect(unavailable.status).toBe("unavailable");
    expect(unavailable.reasonCodes).toContain("book_unavailable");
    expect(quality.status).toBe("degraded");
    expect(quality.reasonCodes).toContain("empty_book_side");
  });

  it("records lastRestSnapshotAt for REST or bootstrap snapshots", () => {
    const builder = new LocalOrderBookBuilder({ nowMs });
    const quality = builder.apply(bookEvent({ source: "rest", isBootstrap: true }));

    expect(quality.lastRestSnapshotAt).toBe(eventTime);
  });
});

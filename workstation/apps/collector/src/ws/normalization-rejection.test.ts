import { describe, it, expect } from "vitest";
import { createHash } from "node:crypto";
import { normalizationRejection } from "./normalization-rejection";
import { L2LiveCanarySession } from "./l2/live-canary";

describe("normalization rejection diagnostics", () => {
  it("hashes the complete payload and bounds diagnostics", () => {
    const payload = Buffer.from(JSON.stringify({ arg: { channel: "books" }, data: "x".repeat(100000) }));
    const diagnostic = normalizationRejection(payload, Object.assign(new Error("e".repeat(5000)), { code: "BAD_BOOK" }), "2026-09-08T00:00:00Z");
    expect(diagnostic).toMatchObject({ channel: "books", error_code: "BAD_BOOK", payload_bytes: payload.length, payload_sha256: createHash("sha256").update(payload).digest("hex") });
    expect(diagnostic.error_message).toHaveLength(1000); expect(JSON.stringify(diagnostic).length).toBeLessThan(1600);
  });
  it("records exact L2 rejected target frames without changing normalization semantics", () => {
    const events: any[] = [];
    const session = new L2LiveCanarySession({ diagnosticSink: e => events.push(e) });
    session.onConnect({ venue: "okx", cycleId: "test", restEndpoint: null });
    session.onRawFrame({ venue: "okx", cycleId: "test", receivedTime: "1000", payload: JSON.stringify({ arg: { channel: "books", instId: "BTC-USDT-SWAP" }, action: "snapshot", data: [{ ts: "bad", seqId: 1, bids: [], asks: [] }] }) });
    expect(events[0]).toMatchObject({ event_type: "NORMALIZATION_REJECTED", venue: "okx", market_type: "perpetual", channel: "books" });
    expect(session.report().venues[0]!.normalizationRejected).toBe(1);
  });
});

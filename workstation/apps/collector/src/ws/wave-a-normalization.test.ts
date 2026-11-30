import { expect, it } from "vitest";
import { L2LiveCanarySession } from "./l2/live-canary";

it("P0-01 A: malformed OKX target body is recognized and rejected", () => {
  const diagnostics: any[] = [];
  const session = new L2LiveCanarySession({ diagnosticSink: e => diagnostics.push(e) });
  session.onConnect({ venue: "okx", cycleId: "a", restEndpoint: null });
  session.onRawFrame({ venue: "okx", cycleId: "a", receivedTime: "1000", payload: JSON.stringify({ arg: { channel: "books", instId: "BTC-USDT-SWAP" }, action: "snapshot", data: {} }) });
  expect(session.report().venues[0]).toMatchObject({ bookFramesObserved: 1, normalizationRejected: 1 });
  expect(diagnostics).toMatchObject([{ event_type: "NORMALIZATION_REJECTED" }]);
});

it("P0-01 B: malformed REST bootstrap publishes rejection evidence", async () => {
  const diagnostics: any[] = [];
  const session = new L2LiveCanarySession({ retryDelayMs: 0, alignmentDelayMs: 0,
    restTextFetcher: async () => ({ rawText: '{"lastUpdateId":"bad","bids":[],"asks":[]}', receivedTime: "1000" }),
    diagnosticSink: e => diagnostics.push(e) });
  session.onConnect({ venue: "binance", cycleId: "b", restEndpoint: "https://fixture.invalid" });
  await new Promise(resolve => setImmediate(resolve));
  expect(session.report().venues[0]!.normalizationRejected).toBe(2);
  expect(diagnostics.filter(e => e.event_type === "NORMALIZATION_REJECTED")).toHaveLength(2);
});

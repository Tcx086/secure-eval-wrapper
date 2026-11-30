import { expect, it, vi } from "vitest";
import { HourlyBarrier } from "./hourly-barrier";

const HOUR = 3_600_000;
const evidence = (ready: number, cycle = "c1") => ({ lanes: { BTCUSDT: { cycle_id: cycle, connected_ms: ready - 1, ready_ms: ready } } });

it("v2 late facts fail the affected prefix but fresh recovery can cover a later hour", () => {
  const receipts: Record<string, unknown>[] = [];
  const barrier = new HourlyBarrier("test", v => { receipts.push(v); }, 0, true, "v2-producer-barrier-v2");
  barrier.live(evidence(1));
  barrier.publish(HOUR, true, {});
  const clock = vi.spyOn(Date, "now").mockReturnValue(HOUR + 1);
  try { barrier.observe(HOUR - 1); } finally { clock.mockRestore(); }
  barrier.live(evidence(HOUR + 2, "c2"));
  barrier.publish(3 * HOUR, true, {});
  expect(receipts.map(v => v.result)).toEqual(["FAIL", "FAIL", "PASS"]);
});

it.each(["binance:MBP_L2", "okx:TRADE_TAPE"])("v2 isolates %s disruption and leaves healthy peers passing", producer => {
  const receipts: Record<string, unknown>[] = [], peers: Record<string, unknown>[] = [];
  const barrier = new HourlyBarrier(producer, v => { receipts.push(v); }, 0, true, "v2-producer-barrier-v2");
  const peer = new HourlyBarrier("peer", v => { peers.push(v); }, 0, true, "v2-producer-barrier-v2");
  barrier.live(evidence(1)); peer.live(evidence(1));
  barrier.publish(HOUR, true, {}); peer.publish(HOUR, true, {});
  barrier.reject(HOUR + 100);
  barrier.live(evidence(HOUR + 200, "c2"));
  barrier.publish(3 * HOUR, true, {}); peer.publish(3 * HOUR, true, {});
  expect(receipts.map(v => v.result)).toEqual(["FAIL", "FAIL", "PASS"]);
  expect(peers.map(v => v.result)).toEqual(["FAIL", "PASS", "PASS"]);
  expect(receipts[2]).toMatchObject({ hour_start_ms: 2 * HOUR, continuous_live: true, live_since_ms: HOUR + 200 });
});

it("v2 fails every overlapped hour and rejects stale resync evidence", () => {
  const receipts: Record<string, unknown>[] = [];
  const barrier = new HourlyBarrier("okx:MBP_L2", v => { receipts.push(v); }, 0, true, "v2-producer-barrier-v2");
  barrier.live(evidence(1));
  barrier.reject(2 * HOUR - 10);
  barrier.live(evidence(1));
  barrier.publish(3 * HOUR, true, {});
  expect(receipts.map(v => v.result)).toEqual(["FAIL", "FAIL", "FAIL"]);
  barrier.live(evidence(3 * HOUR + 1, "c2"));
  barrier.publish(5 * HOUR, true, {});
  expect(receipts.slice(3).map(v => v.result)).toEqual(["FAIL", "PASS"]);
});

it("v2 preserves the preceding hour when disconnect is exactly on its end boundary", () => {
  const receipts: Record<string, unknown>[] = [];
  const barrier = new HourlyBarrier("test", v => { receipts.push(v); }, 0, true, "v2-producer-barrier-v2");
  barrier.live(evidence(1));
  barrier.reject(2 * HOUR);
  barrier.publish(3 * HOUR, true, {});
  expect(receipts.map(v => v.result)).toEqual(["FAIL", "PASS", "FAIL"]);
});

it("acknowledges only quiescent producer prefixes and latches late-data failure", () => {
  const receipts: Record<string, unknown>[] = [];
  const barrier = new HourlyBarrier("test", value => { receipts.push(value); }, 1, true);
  barrier.observe(2);
  barrier.publish(3_600_001, false, { bootstrap: "pending" });
  expect(receipts).toHaveLength(0);
  barrier.publish(3_600_002, true, { live: true });
  expect(receipts[0]).toMatchObject({ through_ms: 3_600_000, result: "PASS" });
  barrier.observe(3_599_999);
  barrier.publish(3_600_100, true, { live: true }, true);
  expect(receipts[1]).toMatchObject({ through_ms: 3_600_100, result: "FAIL" });
});

it.each(["binance:MBP_L2", "okx:MBP_L2", "deribit", "okx:TRADE_TAPE"])("%s keeps a real gap failed after live recovery", producer => {
  const receipts: Record<string, unknown>[] = [];
  const barrier = new HourlyBarrier(producer, value => { receipts.push(value); }, 1, true);
  barrier.publish(3_600_000, true, { live: true });
  barrier.reject();
  barrier.publish(7_200_000, false, { live: false });
  barrier.publish(7_200_001, true, { live: true, reconnected: true });
  barrier.publish(10_800_000, true, { live: true });
  expect(receipts.map(receipt => receipt.result)).toEqual(["PASS", "FAIL", "FAIL"]);
});

it("clean startup is explicit partial evidence and never whole-hour PASS", () => {
  const receipts: Record<string, unknown>[] = [];
  const barrier = new HourlyBarrier("test", v => { receipts.push(v); }, 100, true, "v2-producer-barrier-v2");
  barrier.live(evidence(200)); barrier.publish(2*HOUR, true, {});
  expect(receipts[0]).toMatchObject({result:"FAIL", coverage_state:"PARTIAL_START", continuous_live:false, startup_live_since_ms:200});
  expect(receipts[1]).toMatchObject({result:"PASS", continuous_live:true});
  expect(receipts[1]!.coverage_state).toBeUndefined();
});
it.each(["reject", "invalid", "not-ready", "partial-stop"])("startup %s never receives clean partial classification", fault => {
  const receipts: Record<string, unknown>[] = [];
  const barrier = new HourlyBarrier("test", v => { receipts.push(v); }, 100, true, "v2-producer-barrier-v2");
  if (fault !== "not-ready") barrier.live(evidence(200));
  if (fault === "reject") { barrier.reject(300); barrier.live(evidence(400,"c2")); }
  if (fault === "invalid") barrier.observe(NaN);
  barrier.publish(fault === "partial-stop" ? 500 : HOUR, true, {}, fault === "partial-stop");
  expect(receipts[0]!.coverage_state).toBeUndefined(); expect(receipts[0]!.result).toBe("FAIL");
});

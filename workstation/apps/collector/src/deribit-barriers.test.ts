import { afterEach, expect, it, vi } from "vitest";
import { DeribitBarriers } from "./deribit-barriers";

const HOUR = 3600000;
afterEach(() => vi.restoreAllMocks());
const live = (cycle: string, at: number) => ({ lanes: { source: { cycle_id: cycle, connected_ms: at, ready_ms: at } } });
it.each(["poll", "socket"] as const)("isolates %s failure, keeps shared dependencies failed and requires fresh next-hour recovery", scope => {
  const events: any[] = [];
  const barriers = new DeribitBarriers(0, e => events.push(e), true);
  barriers.pollReady(live("poll", 1)); barriers.socketReady(live("socket", 2));
  barriers.reject(scope, HOUR+100);
  barriers.publish(2*HOUR, true, {});
  expect(events).toHaveLength(2);
  const products = events[1].product_barriers;
  expect(products.option_instrument.result).toBe("FAIL");
  expect(products.option_state.result).toBe(scope === "socket" ? "PASS" : "FAIL");
  expect(products.option_trade.result).toBe(scope === "poll" ? "PASS" : "FAIL");
  if (scope === "poll") barriers.pollReady(live("poll-new", 2*HOUR+1));
  else barriers.socketReady(live("socket-new", 2*HOUR+1));
  barriers.publish(4*HOUR, true, {});
  expect(events[2].result).toBe("FAIL");
  expect(events[3].result).toBe("PASS");
});

it("missing acknowledgements, partial recovery and late facts never prove continuous coverage", () => {
  const events: any[] = [], barriers = new DeribitBarriers(0, e => events.push(e), true);
  barriers.pollReady(live("poll", 1)); barriers.publish(2*HOUR, true, {});
  expect(events[1].product_barriers.option_trade.result).toBe("FAIL");
  expect(events[1].product_barriers.option_state.result).toBe("PASS");
  vi.spyOn(Date, "now").mockReturnValue(2*HOUR+1);
  barriers.observe("option_state", HOUR-1);
  barriers.publish(3*HOUR, true, {});
  expect(events[2].product_barriers.option_state.result).toBe("FAIL");
});

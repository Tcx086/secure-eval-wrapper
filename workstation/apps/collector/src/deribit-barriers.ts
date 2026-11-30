import { HourlyBarrier, type LiveEvidence } from "./hourly-barrier";

/** Same sockets and raw identities; REST and event-channel failures stay distinct. */
export class DeribitBarriers {
  private poll: LiveEvidence | null = null;
  private socket: LiveEvidence | null = null;
  private pending = new Map<number, Record<string, Record<string, unknown>>>();
  readonly products: Record<string, HourlyBarrier>;
  constructor(start: number, emit: (receipt: Record<string, unknown>) => void, enabled: boolean) {
    this.products = Object.fromEntries(["option_trade", "option_instrument", "option_state"].map(product => [product,
      new HourlyBarrier("deribit", receipt => {
        const hour = Number(receipt.hour_start_ms), group = this.pending.get(hour) ?? {};
        group[product] = receipt; this.pending.set(hour, group);
        if (Object.keys(group).length === 3) {
          emit({ ...receipt, result: Object.values(group).every(item => item.result === "PASS") ? "PASS" : "FAIL", product_barriers: group });
          this.pending.delete(hour);
        }
      }, start, enabled, "v2-producer-barrier-v2")
    ]));
  }
  private live(): void {
    if (this.poll) this.products.option_state!.live(this.poll);
    if (this.socket) this.products.option_trade!.live(this.socket);
    if (this.poll && this.socket) {
      const poll = this.poll.lanes.source!, socket = this.socket.lanes.source!;
      this.products.option_instrument!.live({ lanes: { source: { ...socket, ready_ms: Math.max(poll.ready_ms, socket.ready_ms) } } });
    }
  }
  pollReady(evidence: LiveEvidence): void { if (!this.poll) { this.poll = evidence; this.live(); } }
  socketReady(evidence: LiveEvidence): void { this.socket = evidence; this.live(); }
  reject(scope: "poll" | "socket" | "all", at = Date.now()): void {
    if (scope !== "socket") { this.poll = null; this.products.option_state!.reject(at); }
    if (scope !== "poll") { this.socket = null; this.products.option_trade!.reject(at); }
    this.products.option_instrument!.reject(at);
  }
  observe(product: string, at: number): void { this.products[product]?.observe(at); }
  publish(now: number, quiescent: boolean, state: unknown, final = false): void {
    for (const barrier of Object.values(this.products)) barrier.publish(now, quiescent, state, final);
  }
}

const HOUR = 3_600_000;
export type BarrierSchema = "v2-producer-barrier-v1" | "v2-producer-barrier-v2";
export interface LiveEvidence {
  lanes: Record<string, { cycle_id: string; connected_ms: number; ready_ms: number; snapshot_ms?: number }>;
}
/** Ordered producer watermark. Call only after all older asynchronous work settles. */
export class HourlyBarrier {
  private through: number;
  private failed = false;
  private rejectedAt = -1;
  private failures = new Set<number>();
  private intervals: Array<{ start: number; end: number; evidence: LiveEvidence }> = [];
  constructor(readonly producer: string, readonly emit: (value: Record<string, unknown>) => void,
    readonly start = Date.now(), readonly enabled = process.env.V2_HOURLY_BARRIERS === "1",
    readonly schema: BarrierSchema = (process.env.V2_PRODUCER_BARRIER_SCHEMA ?? "v2-producer-barrier-v1") as BarrierSchema) {
    if (!["v2-producer-barrier-v1", "v2-producer-barrier-v2"].includes(schema)) throw new Error("invalid barrier schema");
    this.through = Math.floor(start / 3_600_000) * 3_600_000;
  }
  reject(at = Date.now()): void {
    if (this.schema === "v2-producer-barrier-v1") { this.failed = true; return; }
    this.failures.add(Math.floor(at / HOUR) * HOUR);
    this.rejectedAt = Math.max(this.rejectedAt, at);
    const current = this.intervals.at(-1);
    if (current) current.end = Math.min(current.end, at);
  }
  live(evidence: LiveEvidence): void {
    if (this.schema === "v2-producer-barrier-v1") return;
    const lanes = Object.values(evidence.lanes);
    if (!lanes.length || lanes.some(lane => !lane.cycle_id || !Number.isSafeInteger(lane.ready_ms)
      || !Number.isSafeInteger(lane.connected_ms) || lane.connected_ms < this.start || lane.ready_ms < lane.connected_ms))
      throw new Error("invalid producer recovery evidence");
    const start = Math.max(...lanes.map(lane => lane.ready_ms));
    if (start <= this.rejectedAt) return; // A stale LIVE flag cannot repair a rejected connection.
    const current = this.intervals.at(-1);
    if (current?.end === Infinity && JSON.stringify(current.evidence) === JSON.stringify(evidence)) return;
    if (current?.end === Infinity) current.end = start;
    this.intervals.push({ start, end: Infinity, evidence });
  }
  observe(available: number): void {
    if (!Number.isSafeInteger(available)) { this.failed = true; return; }
    if (available < this.through) {
      if (this.schema === "v2-producer-barrier-v1") this.failed = true;
      else {
        this.failures.add(Math.floor(available / HOUR) * HOUR);
        this.reject(); // Require fresh recovery; durable late-fact evidence stays failed.
      }
    }
  }
  publish(now: number, quiescent: boolean, state: unknown, final = false): void {
    if (!this.enabled || !quiescent) return;
    const through = final ? now : Math.floor(now / 3_600_000) * 3_600_000;
    if (through <= this.through) return;
    if (this.schema === "v2-producer-barrier-v2") {
      for (let hour = Math.floor(this.through / HOUR) * HOUR; hour < through; hour += HOUR) {
        const end = Math.min(hour + HOUR, through);
        const live = this.intervals.find(interval => interval.start < hour && interval.end >= end);
        const pass = !this.failed && !this.failures.has(hour) && end === hour + HOUR && Boolean(live);
        // A clean startup prefix is retained but cannot certify a whole hour.
        const startup = hour < this.start && this.start < end && end === hour + HOUR
          && !this.failed && !this.failures.has(hour) && this.rejectedAt < this.start
          ? this.intervals.find(interval => interval.start >= this.start && interval.start < end && interval.end >= end) : undefined;
        this.emit({ type: "hourly_barrier", schema_version: this.schema, producer: this.producer,
          ...(startup ? { coverage_state: "PARTIAL_START", startup_recovery: startup.evidence,
            startup_live_since_ms: startup.start } : {}),
          started_ms: this.start, hour_start_ms: hour, through_ms: end, published_ms: now,
          collector_state: state, result: pass ? "PASS" : "FAIL", final,
          continuous_live: pass, live_since_ms: live?.start ?? null, recovery: live?.evidence ?? null });
      }
      this.through = through;
      this.intervals = this.intervals.filter(interval => interval.end > through);
      for (const hour of this.failures) if (hour + HOUR <= through) this.failures.delete(hour);
      return;
    }
    this.emit({ type: "hourly_barrier", schema_version: "v2-producer-barrier-v1", producer: this.producer,
      started_ms: this.start, through_ms: through, published_ms: now, collector_state: state,
      result: this.failed ? "FAIL" : "PASS", final });
    this.through = through;
  }
}

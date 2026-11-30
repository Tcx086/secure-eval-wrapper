/** Operational visibility only; never used for storage admission or certification. */
export class LaneHealth {
  private recoveringAt: number | null;
  constructor(startedAt = Date.now()) { this.recoveringAt = startedAt; }
  snapshot(live: boolean, lastFactAt: number | null, now = Date.now()) {
    if (live) this.recoveringAt = null;
    else this.recoveringAt ??= now;
    const recovery = this.recoveringAt === null ? 0 : Math.max(0, now - this.recoveringAt);
    return { health: live ? "LIVE" : recovery < 60_000 ? "RECOVERING" : "DOWN",
      last_fact_age_ms: lastFactAt === null ? null : Math.max(0, now - lastFactAt),
      recovery_duration_ms: recovery, down_duration_ms: Math.max(0, recovery - 60_000) };
  }
}

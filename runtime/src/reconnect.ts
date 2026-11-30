export class ReconnectBudget {
  private failures = 0;
  private readonly restartTimes: number[] = [];
  constructor(readonly policy: { delays_ms: number[]; max_delay_ms: number; max_restarts_per_hour: number; cooldown_ms: number; terminal_failures: number }) {}

  next(now = Date.now()): { state: "RECONNECT" | "COOLDOWN" | "TERMINAL_DEGRADED"; delay_ms: number } {
    this.failures += 1;
    this.restartTimes.push(now);
    while (this.restartTimes.length && this.restartTimes[0]! < now - 3_600_000) this.restartTimes.shift();
    if (this.failures >= this.policy.terminal_failures) return { state: "TERMINAL_DEGRADED", delay_ms: Math.min(60_000, this.policy.cooldown_ms) };
    if (this.restartTimes.length > this.policy.max_restarts_per_hour) return { state: "COOLDOWN", delay_ms: Math.min(60_000, this.policy.cooldown_ms) };
    const index = Math.min(this.failures - 1, this.policy.delays_ms.length - 1);
    return { state: "RECONNECT", delay_ms: Math.min(this.policy.delays_ms[index]!, this.policy.max_delay_ms) };
  }

  reset(): void { this.failures = 0; this.restartTimes.length = 0; }
  get failureCount(): number { return this.failures; }
}

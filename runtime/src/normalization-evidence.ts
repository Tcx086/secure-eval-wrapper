export const validCount = (value: unknown): value is number => typeof value === "number" && Number.isSafeInteger(value) && value >= 0;

// One entry per worker attempt/lane; diagnostics and terminal totals describe the same events.
export class NormalizationEvidence {
  private readonly sources = new Map<string, { observed: number; terminal?: number; invalid: boolean }>();
  start(key: string): void { if (!this.sources.has(key)) this.sources.set(key, { observed: 0, invalid: false }); }
  observe(key: string, cumulative?: unknown): void {
    this.start(key);
    const source = this.sources.get(key)!;
    source.observed = validCount(cumulative) ? Math.max(source.observed, cumulative) : source.observed + 1;
  }
  finish(key: string, total: unknown): void {
    this.start(key);
    const source = this.sources.get(key)!;
    if (!validCount(total) || total < source.observed) source.invalid = true;
    else source.terminal = Math.max(source.terminal ?? 0, total);
  }
  summary() {
    const sources = [...this.sources.values()];
    const count = sources.reduce((sum, source) => sum + Math.max(source.observed, source.terminal ?? 0), 0);
    const complete = sources.length > 0 && sources.every(s => !s.invalid && s.terminal !== undefined) && validCount(count);
    return { count, complete, state: count > 0 ? "KNOWN_NONZERO" as const : complete ? "KNOWN_ZERO" as const : "INCOMPLETE_EVIDENCE" as const };
  }
}

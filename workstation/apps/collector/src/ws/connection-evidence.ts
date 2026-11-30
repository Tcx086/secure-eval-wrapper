/** Bounded operational observations; never used as coverage or root-cause proof. */
export class ConnectionEvidence {
  private opened: number | null = null;
  private frame: number | null = null;
  private market: number | null = null;
  private pong: number | null = null;
  private ping: number | null = null;
  private local: string | null = null;
  private error: string | null = null;
  private heartbeatAt = -Infinity;
  private emitted = 0;
  private suppressed = 0;
  private window = 0;
  private terminal = new Set<string>();
  constructor(readonly id: string, readonly now: () => number) { this.window = now(); }
  observe(kind: "frame" | "market" | "ping" | "pong"): void {
    const at = this.now();
    if (kind === "frame") this.frame = at;
    if (kind === "market") this.market = at;
    if (kind === "ping") this.ping = at;
    if (kind === "pong") this.pong = at;
  }
  event(type: string, detail: Record<string, unknown> = {}): Record<string, unknown> | null {
    const at = this.now();
    if (type === "WS_OPEN") this.opened = at;
    if (type === "WS_LOCAL_CLOSE_REQUEST") this.local ??= String(detail.reason ?? "LOCAL_APPLICATION");
    if (type === "WS_ERROR") this.error = typeof detail.error_code === "string" ? detail.error_code : null;
    const terminal = ["WS_CLOSE", "WS_ERROR", "WS_LOCAL_CLOSE_REQUEST", "SOURCE_STALL"].includes(type);
    if (at - this.window >= 60_000) { this.window = at; this.emitted = 0; }
    if (terminal && this.terminal.has(type)) { this.suppressed++; return null; }
    const limited = !terminal && (this.emitted >= 60 || type === "WS_HEARTBEAT" && at - this.heartbeatAt < 15_000);
    if (limited) {
      this.suppressed++;
      // The CLI consumes rejection counters before suppressing their log line.
      if (!["NORMALIZATION_REJECTED", "WS_SUBSCRIBE_ERROR", "WS_RECONNECT_SCHEDULED", "WS_OPEN", "WS_SUBSCRIBE_ACK", "WS_FIRST_FACT"].includes(type)) return null;
    }
    if (terminal) this.terminal.add(type);
    if (type === "WS_HEARTBEAT") this.heartbeatAt = at;
    this.emitted++;
    const elapsed = (value: number | null) => value === null ? null : Math.max(0, at - value);
    return { ...detail, ...(limited ? { log_suppressed: true } : {}), connection_id: this.id, connection_lifetime_ms: elapsed(this.opened),
      ...(type === "WS_SUBSCRIBE_ACK" ? { time_to_subscription_ms: elapsed(this.opened) } : {}),
      ...(type === "WS_FIRST_FACT" ? { time_to_valid_data_ms: elapsed(this.opened) } : {}),
      since_last_frame_ms: elapsed(this.frame), since_last_valid_data_ms: elapsed(this.market),
      since_last_pong_ms: elapsed(this.pong), since_last_ping_ms: elapsed(this.ping),
      local_close_reason: this.local, transport_error_code: this.error, suppressed_events: this.suppressed,
      ...(type === "WS_CLOSE" ? { disconnect_origin: this.local ? "LOCAL" :
        typeof detail.close_code === "number" && detail.close_code !== 1006 ? "REMOTE_CLOSE_FRAME" : "UNKNOWN",
        root_cause: "UNKNOWN" } : {}) };
  }
}

export class DisconnectPatterns {
  private lifetimes: number[] = [];
  observe(lifetime: number | null): Record<string, unknown> {
    if (lifetime === null) return { recurring_lifetime: false, sample_count: this.lifetimes.length };
    this.lifetimes.push(lifetime);
    if (this.lifetimes.length > 8) this.lifetimes.shift();
    const matches = this.lifetimes.filter(value => Math.abs(value - lifetime) <= Math.max(1000, lifetime * 0.05)).length;
    return { recurring_lifetime: matches >= 3, sample_count: this.lifetimes.length, matching_lifetimes: matches,
      interpretation: "TIMING_CORRELATION_ONLY" };
  }
}

export function redactConnectionDiagnostic(value: unknown, depth = 0): unknown {
  if (depth > 6) return "[TRUNCATED_DEPTH]";
  if (typeof value === "string") return value.replace(/(?:https?|wss?):\/\/[^\s"']+/gi, "[REDACTED_ENDPOINT]")
    .replace(/(Bearer\s+)[^\s"']+/gi, "$1[REDACTED]")
    .replace(/((?:token|secret|password|authorization|api[_-]?key)["']?\s*[:=]\s*["']?)[^\s&,"'}]+/gi, "$1[REDACTED]").slice(0, 2048);
  if (Array.isArray(value)) return value.slice(0, 32).map(item => redactConnectionDiagnostic(item, depth+1));
  if (value && typeof value === "object") return Object.fromEntries(Object.entries(value).slice(0, 48).map(([key, item]) =>
    [key, /token|secret|password|authorization|endpoint|api[_-]?key/i.test(key) ? "[REDACTED]" : redactConnectionDiagnostic(item, depth+1)]));
  return value;
}

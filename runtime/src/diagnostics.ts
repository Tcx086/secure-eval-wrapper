import { appendFileSync, closeSync, existsSync, fsyncSync, mkdirSync, openSync, readFileSync, renameSync, statSync, unlinkSync } from "node:fs";
import path from "node:path";

// Operational evidence only. Two bounded files retain recent events across crashes.
export class DiagnosticJournal {
  constructor(readonly file: string, readonly maximumBytes = 1024 * 1024) {
    if (!Number.isSafeInteger(maximumBytes) || maximumBytes < 16 * 1024) throw new Error("diagnostic bound must be at least 16 KiB");
  }
  append(event: Record<string, unknown>): void {
    const safe = safeDiagnostic({ utc: new Date().toISOString(), monotonic_ms: performance.now(), ...event }) as Record<string, unknown>;
    let line = JSON.stringify(safe) + "\n";
    if (Buffer.byteLength(line) > Math.min(64 * 1024, this.maximumBytes)) {
      const keys = ["utc", "monotonic_ms", "run_id", "operation_id", "parent_operation_id", "session_id", "connection_id", "stage", "event_type", "classification", "source", "capability"];
      line = JSON.stringify({ ...Object.fromEntries(keys.filter(key => key in safe).map(key => [key, String(safe[key]).slice(0, 96)])),
        diagnostic_truncated: true, original_bytes: Buffer.byteLength(line), summary: String(safeDiagnostic(line)).slice(0, 1024) }) + "\n";
    }
    mkdirSync(path.dirname(this.file), { recursive: true });
    if (existsSync(this.file) && statSync(this.file).size + Buffer.byteLength(line) > this.maximumBytes) {
      const previous = `${this.file}.previous`;
      if (existsSync(previous)) unlinkSync(previous);
      renameSync(this.file, previous);
    }
    const fd = openSync(this.file, "a");
    try { appendFileSync(fd, line); fsyncSync(fd); } finally { closeSync(fd); }
  }
}

export function safeDiagnostic(value: unknown, depth = 0): unknown {
  if (depth > 6) return "[TRUNCATED_DEPTH]";
  if (typeof value === "string") {
    const text = value.replace(/(Bearer\s+)[^\s"']+/gi, "$1[REDACTED]")
      .replace(/((?:token|api[_-]?key|secret|password|authorization)["']?\s*[:=]\s*["']?)[^\s&,"'}]+/gi, "$1[REDACTED]")
      .replace(/(?:https?|wss?):\/\/[^\s"']+/gi, "[REDACTED_ENDPOINT]");
    return text.length > 2048 ? `${text.slice(0, 1024)}[TRUNCATED ${text.length - 2048} chars]${text.slice(-1024)}` : text;
  }
  if (Array.isArray(value)) return [...value.slice(0, 32).map(item => safeDiagnostic(item, depth + 1)), ...(value.length > 32 ? ["[TRUNCATED_ARRAY]"] : [])];
  if (value && typeof value === "object") return Object.fromEntries(Object.entries(value).slice(0, 48).map(([key, item]) =>
    [key, /(?:token|secret|password|authorization|api[_-]?key)/i.test(key) ? "[REDACTED]" : safeDiagnostic(item, depth + 1)]));
  return value;
}

export function networkObservation(): Record<string, unknown> {
  if (process.platform !== "linux") return { available: false, reason: "UNSUPPORTED_PLATFORM" };
  try {
    const lines = readFileSync("/proc/net/snmp", "utf8").split("\n").filter(line => line.startsWith("Tcp:"));
    const keys = lines[0]!.split(/\s+/), values = lines[1]!.split(/\s+/);
    return { available: true, scope: "HOST_AGGREGATE_CORRELATION_ONLY", counters: Object.fromEntries(
      ["RetransSegs", "OutRsts", "EstabResets", "AttemptFails"].map(key => [key, values[keys.indexOf(key)] ?? null])) };
  } catch { return { available: false, reason: "KERNEL_EVIDENCE_UNAVAILABLE" }; }
}

// Do not let an unterminated stderr line grow without limit. Preserve its prefix
// (event/classification) and report truncation independently of JSON parsing.
export class DiagnosticLines {
  private prefix = "";
  private discarded = 0;
  constructor(readonly consume: (line: string, discarded: number) => void, readonly limit = 32 * 1024) {}
  push(chunk: string): void {
    const parts = chunk.split("\n");
    for (let i = 0; i < parts.length; i++) {
      const part = parts[i]!;
      const retained = part.slice(0, Math.max(0, this.limit - this.prefix.length));
      const wasTruncated = this.discarded > 0;
      this.prefix += retained; this.discarded += part.length - retained.length;
      if (!wasTruncated && this.discarded > 0) this.consume(this.prefix, this.discarded);
      if (i < parts.length - 1) this.flush();
    }
  }
  flush(): void {
    if (this.prefix || this.discarded) this.consume(this.prefix.replace(/\r$/, ""), this.discarded);
    this.prefix = ""; this.discarded = 0;
  }
}

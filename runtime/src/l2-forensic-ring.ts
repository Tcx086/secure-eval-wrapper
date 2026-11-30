import { mkdir, open, readdir, stat, unlink } from "node:fs/promises";
import path from "node:path";

export interface ForensicRawEntry { at: number; venue: string; cycle_id: string; raw: string }
export interface ForensicRingOptions {
  windowMs?: number; postIncidentMs?: number; incidentCapBytes?: number; dailyCapBytes?: number;
  rollingCapBytes?: number; retentionMs?: number; specimenIntervalMs?: number; specimenDurationMs?: number;
}

// The raw payload cap excludes this fixed metadata envelope, including its newline.
export const FORENSIC_ENVELOPE_BYTES = 4096;
export const FORENSIC_TRIGGERS = new Set(["SEQUENCE_MISMATCH", "BOOTSTRAP_ALIGNMENT_FAILED", "BOOTSTRAP_BUFFER_OVERFLOW",
  "CROSSED_BOOK", "INVALID_DECIMAL", "INVALID_PRICE", "INVALID_SIZE", "CYCLE_MISMATCH",
  "UNEXPECTED_SNAPSHOT", "RECONNECT_FAILURE", "RESYNC_FAILURE"]);
interface EncodedEntry { at: number; data: string; bytes: number }
interface BufferState { records: Map<number, EncodedEntry>; bytes: number; records_dropped: number; bytes_dropped: number }
interface Incident extends BufferState { primary_reason: string; reason_counts: Record<string, number>; started: number; until: number }
const emptyBuffer = (): BufferState => ({ records: new Map(), bytes: 0, records_dropped: 0, bytes_dropped: 0 });

export function forensicPath(root: string, at: number, reason: string, ordinal: number) {
  return path.join(root, `${new Date(at).toISOString().replaceAll(":", "-")}-${reason}-${ordinal}.jsonl`);
}

export class L2ForensicRing {
  private readonly ring = emptyBuffer();
  private active: Incident | null = null;
  private nextSpecimen = 0;
  private ordinal = 0;
  private flushing = false;
  private readonly options: Required<ForensicRingOptions>;
  readonly diagnostics = { health: "HEALTHY" as "HEALTHY" | "DEGRADED", artifacts_dropped: 0,
    daily_cap_drops: 0, rolling_cap_drops: 0, rolling_cap_rotations: 0, busy_drops: 0, io_failures: 0, io_disabled_drops: 0, files_rotated: 0,
    records_dropped: 0, bytes_dropped: 0, last_error: null as string | null, last_error_kind: null as string | null };

  constructor(readonly root: string, options: ForensicRingOptions = {}) {
    this.options = { windowMs: 5 * 60_000, postIncidentMs: 2 * 60_000, incidentCapBytes: 64 * 1024 ** 2,
      dailyCapBytes: 256 * 1024 ** 2, rollingCapBytes: 2 * 1024 ** 3, retentionMs: 7 * 86_400_000,
      specimenIntervalMs: 6 * 3_600_000, specimenDurationMs: 60_000, ...options };
    for (const [name, value] of Object.entries(this.options)) {
      if (!Number.isSafeInteger(value) || value <= 0) throw new Error(`invalid forensic option: ${name}`);
    }
  }

  async record(entry: ForensicRawEntry): Promise<string | null> {
    // Size before encoding: even a single oversized frame never creates a retained JSON copy.
    const bytes = 36 + JSON.stringify(entry.at).length + jsonStringBytes(entry.venue) + jsonStringBytes(entry.cycle_id) + jsonStringBytes(entry.raw);
    const encoded = bytes <= this.options.incidentCapBytes
      ? { at: entry.at, data: JSON.stringify({ at: entry.at, venue: entry.venue, cycle_id: entry.cycle_id, raw: entry.raw }) + "\n", bytes } : null;
    this.append(this.ring, encoded, bytes);
    for (const [key, value] of this.ring.records) {
      if (value.at >= entry.at - this.options.windowMs) break;
      this.ring.records.delete(key); this.ring.bytes -= value.bytes;
    }
    if (!this.nextSpecimen) this.nextSpecimen = entry.at + this.options.specimenIntervalMs;
    if (!this.active && entry.at >= this.nextSpecimen) {
      this.active = { ...emptyBuffer(), primary_reason: "PERIODIC_SPECIMEN", reason_counts: { PERIODIC_SPECIMEN: 1 },
        started: entry.at, until: entry.at + this.options.specimenDurationMs };
      this.nextSpecimen = entry.at + this.options.specimenIntervalMs;
    }
    if (this.active) this.append(this.active, encoded, bytes);
    return this.flushExpired(entry.at);
  }

  trigger(reason: string, at: number): void {
    // INVALID_* remains accepted without retaining arbitrary strings or arbitrary object keys.
    const key = FORENSIC_TRIGGERS.has(reason) ? reason : reason.startsWith("INVALID_") ? "INVALID_OTHER" : null;
    if (!key) throw new Error(`unsupported forensic trigger: ${reason.slice(0, 80)}`);
    if (this.active) {
      this.active.until = Math.max(this.active.until, at + this.options.postIncidentMs);
      this.active.reason_counts[key] = (this.active.reason_counts[key] ?? 0) + 1;
      return;
    }
    // Latest pre-trigger context shares the same byte budget with subsequent recent frames.
    this.active = { ...emptyBuffer(), primary_reason: key, reason_counts: { [key]: 1 }, started: at, until: at + this.options.postIncidentMs,
      records_dropped: this.ring.records_dropped, bytes_dropped: this.ring.bytes_dropped };
    if (this.active.records_dropped) this.diagnostics.health = "DEGRADED";
    for (const entry of this.ring.records.values()) if (entry.at >= at - this.options.windowMs) this.append(this.active, entry, entry.bytes);
  }

  snapshot() {
    return { ...this.diagnostics, active_records: this.active?.records.size ?? 0, active_encoded_bytes: this.active?.bytes ?? 0,
      ring_records: this.ring.records.size, ring_encoded_bytes: this.ring.bytes,
      reason_state_bytes: this.active ? Buffer.byteLength(JSON.stringify(this.active.reason_counts)) : 0,
      active_records_dropped: this.active?.records_dropped ?? 0, active_bytes_dropped: this.active?.bytes_dropped ?? 0 };
  }

  private append(target: BufferState, entry: EncodedEntry | null, bytes: number): void {
    const drop = (size: number) => {
      target.records_dropped++; target.bytes_dropped += size;
      if (target !== this.ring) {
        this.diagnostics.records_dropped++; this.diagnostics.bytes_dropped += size;
        this.diagnostics.health = "DEGRADED";
      }
    };
    if (!entry) { drop(bytes); return; }
    target.records.set(++this.ordinal, entry); target.bytes += bytes;
    while (target.bytes > this.options.incidentCapBytes) {
      const [key, oldest] = target.records.entries().next().value!;
      target.records.delete(key); target.bytes -= oldest.bytes; drop(oldest.bytes);
    }
  }

  async flushExpired(now: number, force = false): Promise<string | null> {
    if (!this.active || (!force && now <= this.active.until)) return null;
    const active = this.active; this.active = null;
    // A real I/O failure disables diagnostic writes for this run, including failed cleanup retries.
    if (this.diagnostics.io_failures) { this.diagnostics.io_disabled_drops++; this.diagnostics.artifacts_dropped++; return null; }
    if (this.flushing) { this.degraded("busy_drops", "FORENSIC_FLUSH_BUSY", "EXPECTED_FORENSIC_BUSY"); return null; }
    this.flushing = true;
    try {
      const metadata = JSON.stringify({ schema_version: "l2-forensic-v2", primary_reason: active.primary_reason,
        reason_counts: active.reason_counts, started: active.started, until: active.until,
        retention_policy: "latest_pre_and_post_trigger_frames", truncated: active.records_dropped > 0,
        records_dropped: active.records_dropped, bytes_dropped: active.bytes_dropped }) + "\n";
      if (Buffer.byteLength(metadata) > FORENSIC_ENVELOPE_BYTES) throw new Error("FORENSIC_METADATA_OVERFLOW");
      const text = metadata + [...active.records.values()].map(entry => entry.data).join("");
      await mkdir(this.root, { recursive: true });
      if (!await this.enforceCaps(now, Buffer.byteLength(text))) return null;
      const target = forensicPath(this.root, now, active.primary_reason, ++this.ordinal);
      // Non-authoritative artifacts need no durable staging queue. Own and remove a failed partial.
      const handle = await open(target, "wx");
      try {
        try { await handle.writeFile(text); await handle.sync(); }
        finally { await handle.close(); }
      } catch (error) {
        await unlink(target);
        throw error;
      }
      return target;
    } catch (error) {
      this.degraded("io_failures", String(error).slice(0, 1000), "UNEXPECTED_FILESYSTEM_IO_FAILURE");
      return null;
    } finally { this.flushing = false; }
  }

  private degraded(counter: "daily_cap_drops" | "rolling_cap_drops" | "busy_drops" | "io_failures", error: string, kind: string): void {
    this.diagnostics.health = "DEGRADED"; this.diagnostics[counter]++; this.diagnostics.artifacts_dropped++;
    this.diagnostics.last_error = error; this.diagnostics.last_error_kind = kind;
  }

  private async enforceCaps(now: number, nextBytes: number): Promise<boolean> {
    const names = (await readdir(this.root)).filter(name => name.endsWith(".jsonl")).sort();
    const remaining = [];
    for (const name of names) {
      const metadata = await stat(path.join(this.root, name));
      if (metadata.mtimeMs < now - this.options.retentionMs) { await unlink(path.join(this.root, name)); this.diagnostics.files_rotated++; }
      else remaining.push({ name, bytes: metadata.size });
    }
    const today = new Date(now).toISOString().slice(0, 10);
    const daily = remaining.filter(file => file.name.startsWith(today)).reduce((sum, file) => sum + file.bytes, 0);
    if (daily + nextBytes > this.options.dailyCapBytes) {
      this.degraded("daily_cap_drops", "FORENSIC_DAILY_CAP", "EXPECTED_FORENSIC_CAP_EXHAUSTION"); return false;
    }
    if (nextBytes > this.options.rollingCapBytes) {
      this.degraded("rolling_cap_drops", "FORENSIC_ROLLING_CAP", "EXPECTED_FORENSIC_CAP_EXHAUSTION"); return false;
    }
    let total = remaining.reduce((sum, file) => sum + file.bytes, 0);
    for (const file of remaining) {
      if (total + nextBytes <= this.options.rollingCapBytes) break;
      await unlink(path.join(this.root, file.name)); total -= file.bytes; this.diagnostics.files_rotated++;
      this.diagnostics.rolling_cap_rotations++; this.diagnostics.health = "DEGRADED";
    }
    return true;
  }
}

// Exact JSON string bytes without allocating an escaped copy of an oversized frame.
function jsonStringBytes(value: string): number {
  let bytes = Buffer.byteLength(value) + 2;
  for (const char of value) {
    const code = char.charCodeAt(0);
    bytes += char === '"' || char === "\\" || "\b\f\n\r\t".includes(char) ? 1
      : code < 32 ? 5 : (char.length === 1 && code >= 0xd800 && code <= 0xdfff) ? 3 : 0;
  }
  return bytes;
}

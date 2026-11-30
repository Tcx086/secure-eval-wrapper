import { canonicalJson } from "./identity.js";
import { setImmediate as yieldTurn } from "node:timers/promises";
import type { FactualRecord } from "./types.js";

// Keep 50k-row persistence batches, but give I/O/timers a turn every 1024 removals.
export const DRAIN_TURN_ROWS = 1024;

export class BoundedEventQueue<T extends { available_time: string } = FactualRecord> {
  private readonly items: Array<{ event: T; bytes: number; enqueuedAt: number } | undefined> = [];
  private head = 0;
  private size = 0;
  private totalBytes = 0;
  private backpressure = false;
  readonly timing = { high_water: 0, last_callback_entry_ms: 0, last_enqueue_ms: 0, last_dequeue_ms: 0,
    max_callback_to_enqueue_ms: 0, max_queue_wait_ms: 0, drain_turns: 0, drained_rows: 0,
    max_drain_turn_ms: 0, max_drain_turn_rows: 0 };

  constructor(readonly maxEvents: number, readonly maxBytes: number, readonly pauseRatio = 0.75, readonly resumeRatio = 0.35) {
    if (!Number.isSafeInteger(maxEvents) || maxEvents <= 0 || !Number.isSafeInteger(maxBytes) || maxBytes <= 0 || resumeRatio <= 0 || pauseRatio >= 1 || resumeRatio >= pauseRatio) throw new Error("invalid bounded queue policy");
  }

  enqueue(event: T, callbackEnteredAt = performance.now()): "ACCEPTED" | "LANDING_BACKPRESSURE" {
    const bytes = Buffer.byteLength(canonicalJson(event));
    if (this.size >= this.maxEvents || this.totalBytes + bytes > this.maxBytes) throw new Error("LANDING_BACKPRESSURE hard queue capacity exhausted after acquisition pause");
    const enqueuedAt = performance.now();
    this.items[(this.head + this.size) % this.maxEvents] = { event, bytes, enqueuedAt };
    this.size++;
    this.totalBytes += bytes;
    this.timing.high_water = Math.max(this.timing.high_water, this.size);
    this.timing.last_callback_entry_ms = callbackEnteredAt;
    this.timing.last_enqueue_ms = enqueuedAt;
    this.timing.max_callback_to_enqueue_ms = Math.max(this.timing.max_callback_to_enqueue_ms, enqueuedAt - callbackEnteredAt);
    if (this.size >= this.maxEvents * this.pauseRatio || this.totalBytes >= this.maxBytes * this.pauseRatio) this.backpressure = true;
    return this.backpressure ? "LANDING_BACKPRESSURE" : "ACCEPTED";
  }

  drain(maxEvents: number, maxBytes: number): T[] {
    const started = performance.now();
    const output: T[] = [];
    let bytes = 0;
    while (this.size && output.length < maxEvents) {
      const next = this.items[this.head];
      if (!next || (output.length > 0 && bytes + next.bytes > maxBytes)) break;
      this.removeHead();
      bytes += next.bytes;
      output.push(next.event);
      this.timing.max_queue_wait_ms = Math.max(this.timing.max_queue_wait_ms, started - next.enqueuedAt);
    }
    this.updateBackpressure();
    this.timing.last_dequeue_ms = started;
    this.timing.drain_turns++;
    this.timing.drained_rows += output.length;
    this.timing.max_drain_turn_rows = Math.max(this.timing.max_drain_turn_rows, output.length);
    this.timing.max_drain_turn_ms = Math.max(this.timing.max_drain_turn_ms, performance.now() - started);
    return output;
  }

  async drainCooperatively(maxEvents: number, maxBytes: number): Promise<T[]> {
    const output: T[] = [];
    const limit = Math.min(maxEvents, this.size);
    let bytes = 0;
    while (output.length < limit && this.size) {
      // The first row may exceed the byte target, exactly as in drain(). Later
      // chunks must not apply that exception again within the same batch.
      if (output.length && bytes + this.items[this.head]!.bytes > maxBytes) break;
      const before = this.totalBytes;
      output.push(...this.drain(Math.min(DRAIN_TURN_ROWS, limit - output.length), maxBytes - bytes));
      bytes += before - this.totalBytes;
      if (output.length < limit && this.size) await yieldTurn();
    }
    return output;
  }

  drainThrough(cutoff: string, maxEvents: number, maxBytes: number): T[] {
    return this.drainAtBoundary(cutoff, true, maxEvents, maxBytes);
  }

  drainBefore(cutoff: string, maxEvents: number, maxBytes: number): T[] {
    return this.drainAtBoundary(cutoff, false, maxEvents, maxBytes);
  }

  private drainAtBoundary(cutoff: string, inclusive: boolean, maxEvents: number, maxBytes: number): T[] {
    const cutoffMs = Date.parse(cutoff);
    if (!Number.isFinite(cutoffMs)) throw new Error("checkpoint cutoff must be an ISO timestamp");
    const output: T[] = [];
    let outputBytes = 0;
    const count = this.size;
    for (let i = 0; i < count; i++) {
      const item = this.removeHead();
      const eligible = inclusive ? Date.parse(item.event.available_time) <= cutoffMs : Date.parse(item.event.available_time) < cutoffMs;
      if (eligible && output.length < maxEvents && (output.length === 0 || outputBytes + item.bytes <= maxBytes)) {
        output.push(item.event);
        outputBytes += item.bytes;
      } else {
        this.items[(this.head + this.size) % this.maxEvents] = item;
        this.size++;
        this.totalBytes += item.bytes;
      }
    }
    this.updateBackpressure();
    return output;
  }

  countThrough(cutoff: string): number {
    return this.countAtBoundary(cutoff, true);
  }

  countBefore(cutoff: string): number {
    return this.countAtBoundary(cutoff, false);
  }

  private countAtBoundary(cutoff: string, inclusive: boolean): number {
    const cutoffMs = Date.parse(cutoff);
    if (!Number.isFinite(cutoffMs)) throw new Error("checkpoint cutoff must be an ISO timestamp");
    let count = 0;
    for (let i = 0; i < this.size; i++) {
      const at = Date.parse(this.items[(this.head + i) % this.maxEvents]!.event.available_time);
      if (inclusive ? at <= cutoffMs : at < cutoffMs) count++;
    }
    return count;
  }

  get depth(): number { return this.size; }
  get bytes(): number { return this.totalBytes; }
  get isBackpressured(): boolean { return this.backpressure; }

  private updateBackpressure(): void {
    if (this.size <= this.maxEvents * this.resumeRatio && this.totalBytes <= this.maxBytes * this.resumeRatio) this.backpressure = false;
  }

  private removeHead() {
    const item = this.items[this.head]!;
    this.items[this.head] = undefined; // Release consumed records immediately; no prefix compaction.
    this.head = (this.head + 1) % this.maxEvents;
    this.size--;
    this.totalBytes -= item.bytes;
    return item;
  }
}

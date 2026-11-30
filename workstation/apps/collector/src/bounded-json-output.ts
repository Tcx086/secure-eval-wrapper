import type { Writable } from "node:stream";

/** Preserve complete JSON lines through normal pipe pressure, with finite limits. */
export class BoundedJsonOutput {
  failure: Error | null = null;
  private deadline: ReturnType<typeof setTimeout> | undefined;
  readonly pressure = { episodes: 0, peak_queued_bytes: 0, max_drain_ms: 0 };
  private pressureStarted = 0;

  constructor(private readonly stream: Writable, private readonly onFailure: (error: Error) => void,
    private readonly maxQueuedBytes = 8 * 1024 * 1024, private readonly timeoutMs = 5_000) {
    stream.on("error", error => this.fail(error));
    stream.once("close", () => this.clearDeadline());
    stream.on("drain", () => {
      this.pressure.max_drain_ms = Math.max(this.pressure.max_drain_ms, performance.now() - this.pressureStarted);
      this.clearDeadline();
    });
  }

  write(value: unknown): void {
    if (this.failure) throw this.failure;
    const line = `${JSON.stringify(value)}\n`;
    if (this.stream.writableLength + Buffer.byteLength(line) > this.maxQueuedBytes) {
      const error = new Error("JSON_OUTPUT_BUFFER_LIMIT");
      this.fail(error);
      throw error;
    }
    // false means accepted into the stream buffer, not a lost/truncated record.
    const accepted = this.stream.write(line);
    this.pressure.peak_queued_bytes = Math.max(this.pressure.peak_queued_bytes, this.stream.writableLength);
    if (!accepted && !this.deadline) {
      this.pressure.episodes++;
      this.pressureStarted = performance.now();
      this.deadline = setTimeout(() => {
        const error = new Error("JSON_OUTPUT_DRAIN_TIMEOUT");
        this.fail(error);
        this.stream.destroy(error);
      }, this.timeoutMs);
    }
  }

  async flush(): Promise<void> {
    if (this.failure) throw this.failure;
    await new Promise<void>((resolve, reject) => {
      const expired = setTimeout(() => {
        const error = new Error("JSON_OUTPUT_DRAIN_TIMEOUT");
        this.fail(error); this.stream.destroy(error); reject(error);
      }, this.timeoutMs);
      this.stream.write("", error => {
        clearTimeout(expired);
        if (error) { this.fail(error); reject(error); }
        else if (this.failure) reject(this.failure);
        else resolve();
      });
    });
  }

  private clearDeadline(): void {
    if (this.deadline) clearTimeout(this.deadline);
    this.deadline = undefined;
  }

  private fail(error: Error): void {
    if (this.failure) return;
    this.failure = error;
    this.clearDeadline();
    // An overflow must not leave an accepted prefix holding the process open forever.
    if (!this.stream.destroyed && this.stream.writableLength) {
      this.deadline = setTimeout(() => { this.stream.destroy(error); this.clearDeadline(); }, this.timeoutMs);
    }
    this.onFailure(error);
  }
}

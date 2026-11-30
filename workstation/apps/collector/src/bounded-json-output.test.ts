import { describe, expect, it, vi } from "vitest";
import { Writable } from "node:stream";
import { setImmediate as yieldTurn } from "node:timers/promises";
import { BoundedJsonOutput } from "./bounded-json-output";

describe("bounded JSON pipe output", () => {
  it.each([2, 500])("specialized facts, statuses and barriers tolerate a %i ms consumer", async delay => {
    const rows: unknown[] = [], failures: Error[] = [];
    const stream = new Writable({ highWaterMark: 1, write(chunk, _encoding, done) {
      if (chunk.length) rows.push(JSON.parse(String(chunk)));
      setTimeout(done, delay);
    } });
    const output = new BoundedJsonOutput(stream, error => failures.push(error));
    const expected = [{ type: "event", payload: "x".repeat(200000) }, { type: "status" }, { type: "hourly_barrier" }];
    for (const row of expected) output.write(row);
    await output.flush();
    expect(rows).toEqual(expected); expect(failures).toEqual([]);
    stream.destroy();
  });

  it("enforces the unchanged 5 s and 8 MiB production limits", async () => {
    vi.useFakeTimers();
    const stream = new Writable({ highWaterMark: 1, write() {} });
    const failure = vi.fn();
    const output = new BoundedJsonOutput(stream, failure);
    try {
      output.write({ event: true });
      await vi.advanceTimersByTimeAsync(4999); expect(failure).not.toHaveBeenCalled();
      await vi.advanceTimersByTimeAsync(1); expect(output.failure?.message).toBe("JSON_OUTPUT_DRAIN_TIMEOUT");
      const large = new BoundedJsonOutput(new Writable({ write(_c, _e, done) { done(); } }), () => {});
      expect(() => large.write({ payload: "x".repeat(8 * 1024 * 1024) })).toThrow("JSON_OUTPUT_BUFFER_LIMIT");
    } finally { stream.destroy(); vi.useRealTimers(); }
  });
  it("delivers a large L2 snapshot and following records as complete ordered lines", async () => {
    const chunks: string[] = [], failures: Error[] = [];
    const stream = new Writable({ highWaterMark: 1024, write(chunk, _encoding, done) {
      chunks.push(String(chunk)); setTimeout(done, 2);
    } });
    const output = new BoundedJsonOutput(stream, e => failures.push(e));
    const records = [{ type: "snapshot", payload: "x".repeat(200_000) }, { type: "delta", sequence: 2 }, { type: "worker_complete" }];
    for (const record of records) output.write(record);
    await output.flush();
    expect(chunks.join("").trim().split("\n").map(line => JSON.parse(line))).toEqual(records);
    expect(failures).toEqual([]);
    stream.destroy();
  });

  it("rejects excess output before appending a partial record", async () => {
    const chunks: string[] = [], failures: Error[] = [];
    const stream = new Writable({ write(chunk, _encoding, done) { chunks.push(String(chunk)); done(); } });
    const output = new BoundedJsonOutput(stream, e => failures.push(e), 64);
    output.write({ valid: true });
    expect(() => output.write({ payload: "x".repeat(100) })).toThrow("JSON_OUTPUT_BUFFER_LIMIT");
    expect(chunks.join("")).toBe('{"valid":true}\n');
    expect(failures).toHaveLength(1);
    await expect(output.flush()).rejects.toThrow("JSON_OUTPUT_BUFFER_LIMIT");
    stream.destroy();
  });

  it("fails once and stops a consumer that never drains", async () => {
    const failures: Error[] = [];
    const stream = new Writable({ highWaterMark: 1, write() {} });
    const output = new BoundedJsonOutput(stream, e => failures.push(e), 1024, 20);
    output.write({ stalled: true });
    await expect(output.flush()).rejects.toThrow("JSON_OUTPUT_DRAIN_TIMEOUT");
    expect(stream.destroyed).toBe(true);
    expect(failures).toHaveLength(1);
  });

  it("sustains 50k ordered Trade facts and barriers through repeated bounded pressure", async () => {
    let count = 0;
    const stream = new Writable({ highWaterMark: 1024, write(chunk, _encoding, done) {
      if (chunk.length) {
        const value = JSON.parse(String(chunk));
        expect(value.ordinal).toBe(count++);
        expect(value.type).toBe(value.ordinal % 1001 === 1000 ? "hourly_barrier" : "event");
      }
      setImmediate(done);
    } });
    const failures: Error[] = [];
    const output = new BoundedJsonOutput(stream, error => failures.push(error));
    for (let ordinal = 0; ordinal < 50_050; ordinal++) {
      output.write({ type: ordinal % 1001 === 1000 ? "hourly_barrier" : "event", ordinal, payload: "x".repeat(64) });
      if (ordinal % 256 === 0) await yieldTurn();
    }
    await output.flush();
    expect(count).toBe(50_050);
    expect(failures).toEqual([]);
    expect(output.pressure.episodes).toBeGreaterThan(0);
    expect(output.pressure.peak_queued_bytes).toBeLessThanOrEqual(8 * 1024 * 1024);
    stream.destroy();
  }, 15_000);

  it("bounds shutdown after overflow even when the accepted prefix never drains", async () => {
    const failures: Error[] = [];
    const stream = new Writable({ highWaterMark: 1, write() {} });
    const output = new BoundedJsonOutput(stream, error => failures.push(error), 64, 20);
    output.write({ first: true });
    expect(() => output.write({ payload: "x".repeat(100) })).toThrow("JSON_OUTPUT_BUFFER_LIMIT");
    await new Promise(resolve => stream.once("close", resolve));
    expect(failures).toHaveLength(1);
    expect(stream.destroyed).toBe(true);
  });

  it("preserves a pipe error as a terminal failure", async () => {
    const failures: Error[] = [];
    const stream = new Writable({ write(_chunk, _encoding, done) { done(new Error("EPIPE")); } });
    const output = new BoundedJsonOutput(stream, error => failures.push(error));
    output.write({ first: true });
    await expect(output.flush()).rejects.toThrow("EPIPE");
    expect(failures).toHaveLength(1);
  });
});

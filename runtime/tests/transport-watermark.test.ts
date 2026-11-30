import { mkdtemp, open, readFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import { describe, expect, it } from "vitest";
import { BoundedEventQueue } from "../src/queue.js";
import { SpoolStore } from "../src/spool.js";
import { WatermarkManager, laneId } from "../src/watermarks.js";
import { trade } from "./helpers.js";

describe("bounded crash-safe transport and watermarks", () => {
  it("atomically finalizes, verifies, and deletes a landed spool batch", async () => {
    const root = await mkdtemp(path.join(tmpdir(), "f0-spool-"));
    const store = new SpoolStore(root, 4, 1_000_000);
    const records = [trade("okx", 1), trade("binance", 2)];
    const first = await store.finalize(records, "runtime-instance:test", "workstation:test", "runtime:test", "2026-08-14T12:01:00Z");
    const second = await store.finalize(records, "runtime-instance:test", "workstation:test", "runtime:test", "2026-08-14T12:01:00Z");
    expect(second.batch_id).not.toBe(first.batch_id);
    expect(second.sha256).not.toBe(first.sha256);
    await store.verify(first);
    await store.acknowledge(first);
    await expect(readFile(first.path)).rejects.toMatchObject({ code: "ENOENT" });
  });

  it("binds live exponent-form numbers without cross-language float reserialization", async () => {
    const root = await mkdtemp(path.join(tmpdir(), "f0-spool-float-"));
    const store = new SpoolStore(root, 4, 1_000_000);
    const record = { ...trade("binance", 1), size: 4.07e-7 };
    const batch = await store.finalize([record], "runtime-instance:test", "workstation:test", "runtime:test", "2026-08-14T12:01:00Z");
    expect((await readFile(batch.path, "utf8"))).toContain('"size":4.07e-7');
    await store.verify(batch);
  });

  it("removes partial temp siblings and applies explicit queue backpressure", async () => {
    const root = await mkdtemp(path.join(tmpdir(), "f0-recover-"));
    const store = new SpoolStore(root, 4, 1_000_000); await store.initialize();
    const handle = await open(path.join(store.pendingRoot, "partial.tmp"), "w"); await handle.write("partial"); await handle.close();
    expect(await store.recoverPartials()).toHaveLength(1);
    const queue = new BoundedEventQueue(4, 1_000_000, 0.75, 0.25);
    expect(queue.enqueue(trade("okx", 1))).toBe("ACCEPTED");
    expect(queue.enqueue(trade("okx", 2))).toBe("ACCEPTED");
    expect(queue.enqueue(trade("okx", 3))).toBe("LANDING_BACKPRESSURE");
    expect(queue.enqueue(trade("okx", 4))).toBe("LANDING_BACKPRESSURE");
    expect(() => queue.enqueue(trade("okx", 5))).toThrow("hard queue capacity");
    expect(queue.drain(3, 1_000_000)).toHaveLength(3);
    expect(queue.isBackpressured).toBe(false);
  });

  it("keeps monotonic verified watermarks and records clock/late diagnostics", async () => {
    const root = await mkdtemp(path.join(tmpdir(), "f0-watermark-"));
    const manager = new WatermarkManager(path.join(root, "watermarks.json"));
    const event = trade("okx", 1);
    manager.observe(event); manager.applyRawLanding({ [laneId(event)]: { max_available_time: event.available_time } }, "2026-08-14T12:01:00Z");
    const late = { ...trade("okx", 2), available_time: "2026-08-14T12:00:00.101Z", received_time: "2026-08-14T12:00:00.100Z", exchange_event_time: "2026-08-14T12:00:00.000Z" };
    manager.observe(late); manager.applyRawLanding({ [laneId(late)]: { max_available_time: late.available_time } }, "2026-08-14T12:02:00Z");
    const clockAhead = { ...trade("okx", 3), available_time: "2026-08-14T12:00:04.001Z", received_time: "2026-08-14T12:00:04.000Z", exchange_event_time: "2026-08-14T12:00:05.000Z" };
    manager.observe(clockAhead);
    const state = manager.all().find((item) => item.lane_id === laneId(event))!;
    expect(state.verified_watermark).toBeNull();
    expect(state.quality).toBe("HEALTHY");
    expect(state.diagnostics.unique_late_events).toBe(1);
    expect(state.diagnostics.watermark_regression_attempts).toBeGreaterThan(1);
    expect(state.diagnostics.exchange_clock_ahead_events).toBeGreaterThan(0);
    await manager.persist();
    const restored = new WatermarkManager(path.join(root, "watermarks.json")); await restored.restore();
    expect(restored.identity()).toBe(manager.identity());
  });
});

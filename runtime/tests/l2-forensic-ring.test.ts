import { mkdtemp, readFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import { describe, expect, it } from "vitest";
import { L2ForensicRing, FORENSIC_ENVELOPE_BYTES } from "../src/l2-forensic-ring.js";

describe("bounded L2 forensic ring", () => {
  it("captures pre/post incident evidence, merges overlap, and clips its hard cap", async () => {
    const root = await mkdtemp(path.join(tmpdir(), "l2-forensic-"));
    const ring = new L2ForensicRing(root, { windowMs: 10, postIncidentMs: 5, incidentCapBytes: 180, dailyCapBytes: 1_000, rollingCapBytes: 1_000 });
    await ring.record({ at: 90, venue: "okx", cycle_id: "c1", raw: "old" });
    await ring.record({ at: 99, venue: "okx", cycle_id: "c1", raw: "before" });
    ring.trigger("SEQUENCE_MISMATCH", 100);
    ring.trigger("CROSSED_BOOK", 102);
    await ring.record({ at: 103, venue: "okx", cycle_id: "c1", raw: "after" });
    const target = await ring.flushExpired(108);
    expect(target).not.toBeNull();
    const text = await readFile(target!, "utf8");
    expect(Buffer.byteLength(text)).toBeLessThanOrEqual(180 + FORENSIC_ENVELOPE_BYTES);
    expect(text).toContain("after");
  });

  it("emits periodic specimens and enforces the daily cap", async () => {
    const now = Date.now();
    const root = await mkdtemp(path.join(tmpdir(), "l2-specimen-"));
    const ring = new L2ForensicRing(root, { specimenIntervalMs: 5, specimenDurationMs: 2 });
    await ring.record({ at: now, venue: "okx", cycle_id: "c1", raw: "normal" });
    await ring.record({ at: now + 5, venue: "okx", cycle_id: "c1", raw: "sample" });
    expect(await ring.record({ at: now + 8, venue: "okx", cycle_id: "c1", raw: "end" })).toContain("PERIODIC_SPECIMEN");

    const capped = new L2ForensicRing(await mkdtemp(path.join(tmpdir(), "l2-cap-")), { dailyCapBytes: 1 });
    await capped.record({ at: now, venue: "okx", cycle_id: "c1", raw: "evidence" });
    capped.trigger("CYCLE_MISMATCH", now);
    expect(await capped.flushExpired(now, true)).toBeNull();
    expect(capped.snapshot()).toMatchObject({ health: "DEGRADED", daily_cap_drops: 1, artifacts_dropped: 1 });
  });
});

import { mkdtemp, readFile, rm } from "node:fs/promises";
import os from "node:os";
import path from "node:path";
import { expect, test, vi } from "vitest";
import { PythonBridge } from "../src/python-bridge.js";
import { ProcessOwner } from "../src/process-owner.js";
import { atomicReplaceJson } from "../src/fs-safe.js";
import { prepareClosedHour, withPreparationOwner, HOUR_PREPARATION_BUDGET_MS, PREPARATION_CHILD_TIMEOUT_MS } from "../src/v2-preparation.js";
import { testL2Config, testConfig } from "./helpers.js";
import { execFile } from "node:child_process";
import { promisify } from "node:util";
import { L2CaptureRun } from "../src/l2-capture.js";

async function rig() {
  const root = await mkdtemp(path.join(os.tmpdir(), "v2-preparation-"));
  const config = testConfig(root), owner = new ProcessOwner("preparation-test");
  const bridge = new PythonBridge(config, owner, { directory: path.join(root, "diagnostics"), run_id: "fixture" });
  const input = path.join(root, "hours", "0", "plan.json");
  await atomicReplaceJson(input, { fixture: "closed-hour" });
  return { root, input, owner, bridge };
}

function progress(turn: number, state = "FREEZE") {
  return { state, jobs: [], failures: [], checkpoint_hash: "c".repeat(64), frontier_hash: "f".repeat(64), turn, maintenance: { maintenance_quiescent: true } };
}

test("frozen 120s/600s admission defers a sixth slow turn without launching it", async () => {
  const r = await rig(); let clock = 0, calls = 0;
  const invoke = vi.spyOn(r.bridge, "runModule").mockImplementation(async (_module, _args, _job, timeout) => {
    expect(timeout).toBe(120000); clock += 110000;
    return progress(++calls);
  });
  try {
    expect(HOUR_PREPARATION_BUDGET_MS).toBe(600000); expect(PREPARATION_CHILD_TIMEOUT_MS).toBe(120000);
    await expect(prepareClosedHour(r.bridge, r.root, r.input, 0, work => work(), { now: () => clock })).rejects.toThrow("DEFERRED_BY_DEADLINE");
    expect(calls).toBe(5);
    const state = JSON.parse(await readFile(path.join(r.root, "hours/0/preparation-attempt.json"), "utf8"));
    expect(state).toMatchObject({ state: "DEFERRED_BY_DEADLINE", budget_ms: 600000, child_timeout_ms: 120000, elapsed_ms: 550000, remaining_ms: 50000, checkpoint_hash: "c".repeat(64) });
    await expect(prepareClosedHour(r.bridge, r.root, r.input, 0, work => work(), { now: () => clock })).rejects.toThrow("DEFERRED_BY_DEADLINE");
    expect(calls).toBe(5); // Same attempt cannot silently obtain another 600s.
    expect(await readFile(path.join(r.root, "diagnostics/preparation.jsonl"), "utf8")).toContain('"DEFERRED_BY_DEADLINE"');
  } finally { invoke.mockRestore(); r.owner.stopAllOwned(); await rm(r.root, { recursive: true, force: true }); }
}, 15000);

test("a late completed child cannot become an on-time hour preparation", async () => {
  const r = await rig(); let clock = 0;
  vi.spyOn(r.bridge, "runModule").mockImplementation(async () => { clock = 600001; return progress(1, "COMPLETED"); });
  try {
    await expect(prepareClosedHour(r.bridge, r.root, r.input, 0, work => work(), { now: () => clock })).rejects.toThrow("BUDGET_EXHAUSTED");
    expect(JSON.parse(await readFile(path.join(r.root, "hours/0/preparation-attempt.json"), "utf8")).state).toBe("FAILED");
  } finally { vi.restoreAllMocks(); r.owner.stopAllOwned(); await rm(r.root, { recursive: true, force: true }); }
}, 15000);

test("OS-owned guardian excludes another owner and ignores stale saved PID identity", async () => {
  const r = await rig(); let release!: () => void;
  const held = new Promise<void>(resolve => { release = resolve; });
  let acquired!: () => void; const ready = new Promise<void>(resolve => { acquired = resolve; });
  try {
    await atomicReplaceJson(path.join(r.root, "preparation-owner.json"), { state: "ACTIVE", owner_id: "stale", pid: process.pid });
    const first = withPreparationOwner(r.bridge, r.root, async () => { acquired(); await held; });
    await ready;
    expect(JSON.parse(await readFile(path.join(r.root, "preparation-owner.json"), "utf8")).previous_state).toBe("STALE");
    await expect(withPreparationOwner(r.bridge, r.root, async () => { throw new Error("must not run"); })).rejects.toThrow("owner unavailable");
    expect(() => r.owner.stopExact(process.pid)).toThrow("unowned PID");
    release(); await first;
    await withPreparationOwner(r.bridge, r.root, async () => {});
    expect(JSON.parse(await readFile(path.join(r.root, "preparation-owner.json"), "utf8")).state).toBe("COMPLETED");
  } finally { release?.(); r.owner.stopAllOwned(); await rm(r.root, { recursive: true, force: true }); }
}, 15000);

test("real Node boundary, bridge, Python turns and resume preserve verified progress", async () => {
  const r = await rig();
  const config = await testL2Config(r.root);
  Object.assign(config.paths, { state_root: path.join(r.root, "l2-state"), dataset_root: path.join(r.root, "l2-data"), backtest_root: r.bridge.config.paths.backtest_root });
  const l2 = new L2CaptureRun(config, "bounded");
  (l2 as any).activeIndex.observed_at = new Date().toISOString();
  try {
    // Fixture setup only; the primary measurement invokes the production path.
    await promisify(execFile)(r.bridge.config.paths.python_path, ["-B", "-c",
      "import sys;from pathlib import Path;from backtest.tests.support.v2_preparation import fixture;root=Path(sys.argv[1]);(root/'hours/0/plan.json').unlink();fixture(root)", r.root],
      { cwd: path.dirname(r.bridge.config.paths.backtest_root), windowsHide: true, env: { ...process.env, PYTHONPATH: path.dirname(r.bridge.config.paths.backtest_root), PYTHONDONTWRITEBYTECODE: "1" } });
    const result = await prepareClosedHour(r.bridge, r.root, r.input, 0, work => l2.atMaintenanceBoundary(work));
    expect(result).toMatchObject({ state: "COMPLETED", turn: 17 });
    expect(result.jobs).toHaveLength(1); expect(result.failures).toHaveLength(15);
    const resumed = await prepareClosedHour(r.bridge, r.root, r.input, 0, work => l2.atMaintenanceBoundary(work));
    expect(resumed.checkpoint_hash).toBe(result.checkpoint_hash);
    const lines = (await readFile(path.join(r.root, "diagnostics/bridge.jsonl"), "utf8")).trim().split("\n").map(line => JSON.parse(line));
    const stages = lines.filter(event => event.stage === "CHILD_STAGE").map(event => event.detail.stage);
    expect(stages).toEqual(expect.arrayContaining(["PYTHON_ENTRY", "COMPACTION_START", "FREEZE_IDENTITY_START", "CHECKPOINT_WRITE_END", "RESULT_FLUSH"]));
    expect(lines.filter(event => event.stage === "CALL_START")).toHaveLength(19);
    expect(lines.filter(event => event.stage === "CALL_START")[1]!.checkpoint).toMatch(/preparation-checkpoint\.json$/);
    expect(lines.filter(event => event.stage === "CALL_START").every(event => event.configured_timeout_ms === 120000)).toBe(true);
  } finally { r.owner.stopAllOwned(); (l2 as any).owner.stopAllOwned(); await rm(r.root, { recursive: true, force: true }); }
}, 60000);

import path from "node:path";
import os from "node:os";
import { existsSync } from "node:fs";
import { mkdtemp, readFile, rm, writeFile } from "node:fs/promises";
import { execFileSync } from "node:child_process";
import { pathToFileURL } from "node:url";
import { afterEach, expect, test, vi } from "vitest";
import { admitL2Paths, PathAdmissionError } from "../src/path-admission.js";
import { preflightV2Paths, runV2Capture } from "../src/v2-capture.js";
import { runMicrostructureCapture } from "../src/microstructure-capture.js";
import { L2CaptureRun } from "../src/l2-capture.js";
import { L2SpoolStore } from "../src/l2-persistence.js";
import { PersistentL2Writer } from "../src/l2-persistent-writer.js";
import * as l2 from "../src/l2-config.js";
import { ProcessOwner } from "../src/process-owner.js";
import { PythonBridge } from "../src/python-bridge.js";
import { Supervisor } from "../src/supervisor.js";
import { testConfig, testL2Config } from "./helpers.js";

afterEach(() => vi.restoreAllMocks());
const windows = test.skipIf(process.platform !== "win32");
const failedRoot = "X:/example-tests0/v2-pre-retry-4h-smoke-20260101T000000Z-aaaaaaaa/v2-pre-retry-4h-111111111111-aaaaaaaa";
const failedId = "v2-pre-retry-4h-111111111111-aaaaaaaa";

windows("synthetic over-budget layout reports structured budget without touching authority", async () => {
  expect(path.win32.join(failedRoot, "l2-data", failedId, "parquet/controls/schema_v1/venue=binance/symbol=BTCUSDT/date=2026-10-04/.part-1-2-9d1eb04b9d50cc19.parquet.5136.tmp").length).toBe(265);
  await expect(preflightV2Paths(failedRoot, failedId)).rejects.toMatchObject({ code: "V2_PATH_BUDGET_EXCEEDED",
    report: { result: "FAIL", platform: "win32", acquisition_started: false, host_supported_maximum: 259,
      candidate_length: 312, root_budgets: { dataset: { maximum_safe_root_length: 50 } } } });
});

windows.each([
  ["X:/example-tests0/v2-current-access-evidence/smoke-b", "v2-current-access-b", "PASS"],
  ["X:/example-tests0/v2-smoke/s-0123456789abcdef", "s-0123456789abcdef", "PASS"],
  ["X:/example-tests0/fresh-24h-v2-production/fresh-24h-v2-111111111111", "fresh-24h-v2-111111111111", "FAIL"],
])("synthetic long/short configuration %s follows the approved full-width contract", async (root, id, expected) => {
  if (expected === "PASS") expect((await preflightV2Paths(root!, id!)).result).toBe("PASS");
  else await expect(preflightV2Paths(root!, id!)).rejects.toMatchObject({ report: { candidate_length: 264, result: "FAIL" } });
});

windows.each(["v2", "direct-l2", "combined", "standalone-writer"])("%s rejects before workers, subscriptions, spool or partial authority", async entry => {
  const root = path.join(os.tmpdir(), "unstarted-" + "x".repeat(140));
  expect(existsSync(root)).toBe(false);
  const config = await testL2Config(root);
  config.paths.state_root = root;
  config.paths.dataset_root = root;
  const spawn = vi.spyOn(ProcessOwner.prototype, "spawn").mockImplementation(() => { throw new Error("unexpected acquisition"); });
  const source = vi.spyOn(Supervisor.prototype, "runBounded");
  const spool = vi.spyOn(L2SpoolStore.prototype, "initialize");
  const bridge = vi.spyOn(PythonBridge.prototype, "runModule");
  const ws = vi.spyOn(globalThis, "WebSocket");
  if (entry === "v2") await expect(runV2Capture(root, "unstarted", 1)).rejects.toBeInstanceOf(PathAdmissionError);
  if (entry === "direct-l2") await expect(new L2CaptureRun(config, "unstarted").run(1)).rejects.toBeInstanceOf(PathAdmissionError);
  if (entry === "combined") {
    config.paths.state_root = path.join(root, "l2");
    vi.spyOn(l2, "loadL2Config").mockResolvedValue(config);
    await expect(runMicrostructureCapture("config/microstructure-capture-v1.json", "unstarted", 1)).rejects.toBeInstanceOf(PathAdmissionError);
  }
  if (entry === "standalone-writer") {
    const writer = new PersistentL2Writer(new PythonBridge(config, new ProcessOwner("admission-test")), root, root);
    await expect(writer.start()).rejects.toBeInstanceOf(PathAdmissionError);
    expect(writer.spawnCount).toBe(0);
  }
  for (const call of [spawn, source, spool, bridge, ws]) expect(call).not.toHaveBeenCalled();
  expect(existsSync(root)).toBe(false); // no factual rows, contract, init or spool ownership
});

test("shared Node layout and atomic temporary suffixes fit a short configuration", async () => {
  const config = await testL2Config(os.tmpdir());
  config.paths.state_root = path.resolve(os.tmpdir(), "a");
  config.paths.dataset_root = config.paths.state_root;
  expect(admitL2Paths(config, "s").result).toBe("PASS");
});

windows("owner rejects before Scheduler dispatch and before evidence creation", () => {
  const python = testConfig(os.tmpdir()).paths.python_path;
  const script = `import runpy,sys,json\nfrom pathlib import Path\nsys.path.insert(0,str(Path('scripts').resolve()))\nplan=runpy.run_path('scripts/owned-lifetime.py')['plan']\nm=json.loads(sys.argv[1])\ntry:\n plan(m)\nexcept ValueError as e:\n print(str(e))\nelse:\n raise AssertionError('owner admitted unsafe root')`;
  const evidence = path.join(os.tmpdir(), "admission-owner-unstarted");
  expect(existsSync(evidence)).toBe(false);
  const text = execFileSync(python, ["-B", "-c", script, JSON.stringify({ mode: "v2-capture", duration_ms: 14_400_000,
    run_id: failedId, run_root: failedRoot, evidence_root: evidence, node: process.execPath })], { encoding: "utf8" });
  expect(text).toContain("V2_PATH_BUDGET_EXCEEDED");
  expect(existsSync(evidence)).toBe(false);
});

windows("qualification proposal and preparation CLI leave factual and owner leaves absent", async () => {
  const anchor = await mkdtemp(path.join(os.tmpdir(), "q-"));
  const template = path.join(anchor, "template.json"), candidate = path.join(anchor, "candidate.json");
  const python = testConfig(anchor).paths.python_path;
  const command = ["--import", pathToFileURL(path.resolve("node_modules/tsx/dist/loader.mjs")).href, "scripts/prepare-v2-smoke.ts", template];
  try {
    await writeFile(template, JSON.stringify({ mode: "v2-capture", duration_ms: 14_400_000, node: process.execPath }));
    expect(() => execFileSync(process.execPath, command, { stdio: "pipe" })).toThrow(/explicit absolute authority anchor required/);
    const manifest = JSON.parse(execFileSync(process.execPath, [...command, anchor], { encoding: "utf8" }));
    expect(manifest.authority_anchor).toBe(anchor);
    expect(manifest.smoke_base).toBe(path.join(anchor, "v2-smoke"));
    expect(manifest.evidence_root).toBe(path.join(manifest.qualification_root, "owner"));
    expect(existsSync(manifest.smoke_base)).toBe(false);
    await writeFile(candidate, JSON.stringify(manifest));
    const report = JSON.parse(execFileSync(python, ["-B", "scripts/v2_smoke_readiness.py", "prepare", candidate,
      "--diagnostics", anchor], { encoding: "utf8" }));
    expect(report.result).toBe("PASS");
    expect(report.path_admission.result).toBe("PASS");
    expect(existsSync(manifest.smoke_base)).toBe(true);
    expect(existsSync(manifest.run_root)).toBe(false);
    expect(existsSync(manifest.evidence_root)).toBe(false);
    expect(existsSync(`${manifest.evidence_root}.lifetime`)).toBe(false);
    expect(JSON.parse(await readFile(report.manifest, "utf8"))).toEqual(manifest);
  } finally { await rm(anchor, { recursive: true, force: true }); }
});

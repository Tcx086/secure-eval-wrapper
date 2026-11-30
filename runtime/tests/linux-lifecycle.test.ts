import { once } from "node:events";
import { mkdir, mkdtemp, readFile, rm, writeFile } from "node:fs/promises";
import os from "node:os";
import path from "node:path";
import { afterEach, expect, test, vi } from "vitest";
import { loadConfig } from "../src/config.js";
import * as configModule from "../src/config.js";
import { ProcessOwner } from "../src/process-owner.js";
import { RecoveryManager } from "../src/recovery.js";
import { Supervisor } from "../src/supervisor.js";
import { canaryDeadline } from "../src/canary-deadline.js";
import { L2CaptureRun, enforceWorkerCoverage } from "../src/l2-capture.js";
import { preflightV2Paths } from "../src/v2-capture.js";
import { testConfig, testL2Config } from "./helpers.js";

afterEach(() => { vi.restoreAllMocks(); vi.unstubAllEnvs(); });

test("unmanaged V2 relocates both profiles and uses the active interpreter", async () => {
  const root = path.join(path.parse(process.cwd()).root, "public-v2");
  const python = testConfig(root).paths.python_path;
  vi.stubEnv("MICROSTRUCTURE_MANAGED_LINUX", "0");
  vi.stubEnv("MICROSTRUCTURE_PYTHON", python);
  const loaded = vi.spyOn(configModule, "loadConfig");
  await preflightV2Paths(root, "s");
  expect(loaded.mock.calls[0]?.[1]).toMatchObject({
    python_path: python, node_path: process.execPath,
    backtest_root: path.resolve("../backtest"), workstation_root: path.resolve("../workstation"),
  });
});

test("relocation validates the original profile and preserves source identity", async () => {
  const root = await mkdtemp(path.join(os.tmpdir(), "relocated-"));
  try {
    const file = path.resolve("config/research-first-capture-v2.json");
    const raw = JSON.parse(await readFile(file, "utf8"));
    const paths = testConfig(root).paths;
    expect(await loadConfig(file, paths)).toMatchObject({ paths, config_identity: raw.config_identity });
    raw.disk.minimum_free_bytes = 1;
    const corrupt = path.join(root, "corrupt.json");
    await writeFile(corrupt, JSON.stringify(raw));
    await expect(loadConfig(corrupt, paths)).rejects.toThrow("config_identity mismatch");
  } finally { await rm(root, { recursive: true, force: true }); }
});

test("managed path admission denies missing storage configuration before writes", async () => {
  const root = await mkdtemp(path.join(os.tmpdir(), "managed-"));
  try {
    vi.stubEnv("MICROSTRUCTURE_MANAGED_LINUX", "1");
    vi.stubEnv("MICROSTRUCTURE_ROLE", "RESEARCH");
    await expect(preflightV2Paths(path.join(root, "run"), "run")).rejects.toThrow("explicit role");
    vi.stubEnv("MICROSTRUCTURE_ROLE", "COLLECTOR");
    vi.stubEnv("MICROSTRUCTURE_NODE", process.execPath);
    vi.stubEnv("MICROSTRUCTURE_PYTHON", testConfig(root).paths.python_path);
    vi.stubEnv("COLLECTOR_CONFIG", path.join(root, "missing-deployment.json"));
    await expect(preflightV2Paths(path.join(root, "run"), "run")).rejects.toThrow();
    await expect(readFile(path.join(root, "run", "v2-run-contract.json"))).rejects.toMatchObject({ code: "ENOENT" });
  } finally { await rm(root, { recursive: true, force: true }); }
});

test("owned workers cannot detach", () => {
  expect(() => new ProcessOwner("fixture").spawn("detached", process.execPath, [], { detached: true })).toThrow("cannot detach");
});

test("graceful stop terminates ingestion and preserves the shared persistence child", async () => {
  const root = await mkdtemp(path.join(os.tmpdir(), "graceful-"));
  const owner = new ProcessOwner("fixture");
  const supervisor = new Supervisor(testConfig(root), {} as any, owner);
  const capture = owner.spawn("capture", process.execPath, ["-e", "setInterval(()=>{},1000)"], { stdio: "ignore" });
  const writer = owner.spawn("writer", process.execPath, ["-e", "setInterval(()=>{},1000)"], { stdio: "ignore" });
  (supervisor as any).capturePids.add(capture.owned_pid);
  const closed = once(capture.child, "close");
  try {
    supervisor.gracefulStop();
    await closed;
    expect(owner.isOwned(writer.owned_pid)).toBe(true);
  } finally {
    const writerClosed = once(writer.child, "close");
    owner.stopAllOwned(); await writerClosed;
    await rm(root, { recursive: true, force: true });
  }
});

test("L2 operator stop reuses durable abort and cannot report PASS", async () => {
  const root = await mkdtemp(path.join(os.tmpdir(), "l2-stop-"));
  const run = new L2CaptureRun(await testL2Config(root), "stop") as any;
  vi.spyOn(run, "writeStatus").mockResolvedValue(undefined);
  const shutdown = vi.spyOn(run.writer, "shutdown");
  try {
    await run.requestStop();
    expect(run.shutdownRequested).toBe(true);
    expect(run.failure.message).toBe("CAPTURE_INTERRUPTED");
    expect(run.unsafeDurability).toBe(false);
    expect(run.report().capture_result).toBe("FAIL");
    expect(shutdown).not.toHaveBeenCalled();
  } finally { await rm(root, { recursive: true, force: true }); }
});

test("Canary absolute deadline consumes variable startup delay without extending capture", () => {
  for (const delay of [0, 1499, 5000, 119999]) {
    const env = { MICROSTRUCTURE_MANAGED_LINUX: "1", MICROSTRUCTURE_CANARY_DEADLINE_MS: "121000" };
    expect(canaryDeadline(120000, env, 1000 + delay)).toBe(121000);
  }
  expect(canaryDeadline(120000, {}, 1000)).toBeUndefined();
  for (const value of ["NaN", "1000", "121001"]) {
    expect(() => canaryDeadline(120000, { MICROSTRUCTURE_MANAGED_LINUX: "1", MICROSTRUCTURE_CANARY_DEADLINE_MS: value }, 1000)).toThrow("INVALID_CANARY");
  }
});

test("L2 shared deadline rejects early, mismatched and interrupted worker completion", () => {
  const completion: any = {expected_stop:true,stopReason:"max_runtime_reached",requested_duration_ms:120000,
    capture_deadline_ms:121000,started_at:new Date(2500).toISOString(),completed_at:new Date(121000).toISOString(),elapsed_ms:118500};
  expect(() => enforceWorkerCoverage(completion,120000,[],121000)).not.toThrow();
  for (const override of [{stopReason:"user_interrupt"},{capture_deadline_ms:122000},
    {completed_at:new Date(120999).toISOString(),elapsed_ms:118499},{elapsed_ms:118499}]) {
    expect(() => enforceWorkerCoverage({...completion,...override},120000,[],121000)).toThrow("L2_WORKER_EARLY_EXIT");
  }
  // The legacy production elapsed-duration contract remains strict.
  expect(() => enforceWorkerCoverage(completion,120000,[])).toThrow("L2_WORKER_EARLY_EXIT");
});

test.skipIf(process.platform !== "linux")("planned cutoff signals acquisition only and keeps the shared writer alive", async () => {
  const root=await mkdtemp(path.join(os.tmpdir(),"canary-signal-"));
  const owner=new ProcessOwner("fixture");
  const supervisor=new Supervisor(testConfig(root),{} as any,owner);
  const capture=owner.spawn("capture",process.execPath,["-e","process.on('SIGUSR2',()=>process.exit(0));console.log('ready');setInterval(()=>{},1000)"],{stdio:["ignore","pipe","ignore"]});
  const writer=owner.spawn("writer",process.execPath,["-e","setInterval(()=>{},1000)"],{stdio:"ignore"});
  (supervisor as any).capturePids.add(capture.owned_pid);
  try {
    await once(capture.child.stdout!,"data");
    const closed=once(capture.child,"close");
    supervisor.deadlineStop();
    expect((await closed)[0]).toBe(0);
    expect(owner.isOwned(writer.owned_pid)).toBe(true);
  } finally {
    const closed=once(writer.child,"close");owner.stopAllOwned();await closed;
    await rm(root,{recursive:true,force:true});
  }
});

test("startup expiry rejects before creating heartbeat timers or acquisition children", async () => {
  const root=await mkdtemp(path.join(os.tmpdir(),"canary-expiry-"));
  const config=testConfig(root),owner=new ProcessOwner("expiry");
  await mkdir(config.paths.database_root,{recursive:true});
  const supervisor=new Supervisor(config,{} as any,owner);
  let now=Date.now();const deadline=now+120000;
  vi.spyOn(Date,"now").mockImplementation(()=>now);
  vi.spyOn(RecoveryManager.prototype,"recover").mockImplementation(async()=>{
    now=deadline+1;
    return {state:"RECOVERY_COMPLETE",removed_partials:[],removed_orphan_metadata:[],recovered_batches:[],unrecovered_finalized_batches:[]};
  });
  const intervals=vi.spyOn(globalThis,"setInterval"),spawn=vi.spyOn(owner,"spawn");
  try {
    await expect(supervisor.runBounded("expiry",120000,600000,{capture_deadline_ms:deadline})).rejects.toThrow("INVALID_CANARY_CAPTURE_WINDOW");
    expect(intervals).not.toHaveBeenCalled();expect(spawn).not.toHaveBeenCalled();
  } finally {await rm(root,{recursive:true,force:true});}
});

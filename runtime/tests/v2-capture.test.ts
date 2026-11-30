import { mkdir, mkdtemp, readFile, rm } from "node:fs/promises";
import os from "node:os";
import path from "node:path";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { L2CaptureRun } from "../src/l2-capture.js";
import { ProcessOwner } from "../src/process-owner.js";
import { PythonBridge } from "../src/python-bridge.js";
import { Supervisor } from "../src/supervisor.js";
import { runV2Capture, recoverV2Capture } from "../src/v2-capture.js";
import { canonicalJson, sha256 } from "../src/identity.js";
import * as coinbase from "../src/coinbase-capture.js";
import * as canary from "../src/canary-deadline.js";
import * as configuration from "../src/config.js";
import * as l2Configuration from "../src/l2-config.js";
import { testConfigFromFile, testL2Config } from "./helpers.js";

beforeEach(async () => {
  const spawn = ProcessOwner.prototype.spawn;
  vi.spyOn(ProcessOwner.prototype, "spawn").mockImplementation(function(this: ProcessOwner, job, executable, args, options) {
    if (!job.startsWith("v2-preparation-owner:")) return spawn.call(this, job, executable, args, options);
    const ready = JSON.stringify({ state: "ACTIVE", owner_id: args.at(-1) });
    return spawn.call(this, job, process.execPath, ["-e", `process.stdout.write(${JSON.stringify(ready + "\n")});process.stdin.on('data',()=>process.exit(0))`], options);
  });
  vi.spyOn(configuration, "loadConfig").mockImplementation(async file => testConfigFromFile(file, os.tmpdir()));
  const l2Config = await testL2Config(os.tmpdir());
  vi.spyOn(l2Configuration, "loadL2Config").mockImplementation(async () => structuredClone(l2Config));
});

vi.mock("../src/coinbase-capture.js", () => ({ runCoinbaseCapture: vi.fn(async () => {}) }));

vi.mock("node:child_process", async importOriginal => {
  const actual = await importOriginal<typeof import("node:child_process")>();
  const { promisify } = await import("node:util");
  return { ...actual, execFile: Object.assign(() => {}, { [promisify.custom]: async (_command: string, args: string[]) =>
    ({ stdout: args.includes("rev-parse") ? "a".repeat(40) : "" }) }) };
});

test.each(["SIGTERM", "SIGINT", "planned-cutoff", "early-planned-cutoff", "binance-disconnect", "okx-disconnect", "coinbase-disconnect", "coinbase-auth", "coinbase-gap",
  "deribit-poll", "deribit-disconnect", "hyperliquid-missing", "certifier-death", "compactor-death",
  "certificate-publication", "checkpoint", "disk-pressure", "required-hour-missing", "optional-bybit-absent",
  "binance-required-hour-missing", "okx-required-hour-missing", "deribit-required-hour-missing", "hyperliquid-required-hour-missing", "coinbase-deferred", "hourly-maintenance-turns", "V2_PREPARATION_TURN_BOUND_REACHED"])(
  "production terminal retains isolated %s outcome", async fault => {
    const directory = await mkdtemp(path.join(os.tmpdir(), "v2-fault-")), root = path.join(directory,"capture");
    const manifest = JSON.parse(await readFile(path.resolve("config/microstructure-v2-sources.json"),"utf8"));
    const start = Date.now(), end = start+100;
    vi.spyOn(Date,"now").mockReturnValue(start);
    const qualifyCoinbase = ["coinbase-disconnect", "coinbase-auth", "coinbase-gap"].includes(fault);
    const identities = manifest.products.filter((p: any) => p.required || (qualifyCoinbase && p.venue === "coinbase")).map((p: any) => ({...p,run_id:"fault",
      start_ms:Math.floor(start/3_600_000)*3_600_000,end_ms:(Math.floor(start/3_600_000)+1)*3_600_000}));
    if (fault.endsWith('planned-cutoff')) vi.spyOn(canary,"canaryDeadline").mockReturnValue(end);
    const plannedRaw=vi.spyOn(Supervisor.prototype,"deadlineStop");
    const plannedL2=vi.spyOn(L2CaptureRun.prototype,"deadlineStop");
    const baseline = ["planned-cutoff", "optional-bybit-absent", "coinbase-deferred", "hourly-maintenance-turns"].includes(fault);
    vi.spyOn(L2CaptureRun.prototype, "requestStop").mockResolvedValue(undefined);
    let maintenanceTurns = 0;
    const barrier = (producer: string, result="PASS") => ({schema_version:"v2-producer-barrier-v1",producer,
      through_ms:end,published_ms:end,result,durable_barrier:"PASS"});
    // Inject at real orchestration boundaries. Actual protocol, storage, child
    // termination, capability validation and Scheduler cases run separately.
    vi.spyOn(coinbase,"runCoinbaseCapture").mockImplementation(async (_r,_s,_e,_b,_land,onBarrier,unavailable) => {
      if (fault.startsWith("coinbase-")) unavailable(fault);
      else await onBarrier(barrier("coinbase"));
    });
    vi.spyOn(L2CaptureRun.prototype,"run").mockImplementation(async function (this: L2CaptureRun,_duration,_max,deadline) {
      if(fault.endsWith("planned-cutoff"))expect(deadline).toBe(end);
      for (const venue of ["binance","okx"]) await this.hooks!.on_barrier(barrier(`${venue}:MBP_L2`,fault===`${venue}-disconnect`?"FAIL":"PASS"));
      await this.hooks!.before_finalize!();
      return {capture_result:"PASS",maintenance_result:"PASS"} as any;
    });
    vi.spyOn(Supervisor.prototype,"runBounded").mockImplementation(async function (this: Supervisor,_id,_duration,_bound,hooks) {
      if (fault === "SIGTERM" || fault === "SIGINT") process.emit(fault);
      if (fault.endsWith('planned-cutoff')) {
        expect(hooks?.capture_deadline_ms).toBe(end);
        vi.spyOn(Date,"now").mockReturnValue(fault==='planned-cutoff'?end:end-1);
        process.emit('SIGUSR2');
        expect(plannedRaw).toHaveBeenCalledTimes(fault==='planned-cutoff'?1:0);
        expect(plannedL2).toHaveBeenCalledTimes(fault==='planned-cutoff'?1:0);
      }
      expect(_bound).toBe(86_400_000);
      expect(this.config.required_lanes.some((lane: string) => lane.startsWith("bybit|"))).toBe(false);
      for (const producer of ["binance:TRADE_TAPE","okx:TRADE_TAPE","deribit","hyperliquid"]) {
        if (fault === "required-hour-missing" && producer === "hyperliquid") continue;
        if (fault === `${producer.split(":")[0]}-required-hour-missing`) continue;
        await hooks!.on_barrier!(barrier(producer,fault.startsWith(`${producer}-`)?"FAIL":"PASS"));
      }
      return {state:"HEALTHY"} as any;
    });
    vi.spyOn(PythonBridge.prototype,"runModule").mockImplementation(async (module,args) => {
      if (args[0] === "init") return {expected_segments:identities,contract_hash:"fixture"};
      if (args[0] === "turn") {
        if (["compactor-death","disk-pressure"].includes(fault)) throw new Error(fault);
        if (fault === "hourly-maintenance-turns" && maintenanceTurns++ < 2)
          return { state: "COMPACTION", checkpoint_hash: "c".repeat(64), frontier_hash: "f".repeat(64), turn: maintenanceTurns, maintenance: { maintenance_quiescent: false }, jobs: [], failures: [] };
        if (fault === "V2_PREPARATION_TURN_BOUND_REACHED") {
          maintenanceTurns++;
          return { state: "COMPACTION", checkpoint_hash: "c".repeat(64), frontier_hash: "f".repeat(64), turn: maintenanceTurns, maintenance: { maintenance_quiescent: false }, jobs: [], failures: [] };
        }
        const plan = JSON.parse(await readFile(args[4]!,"utf8"));
        return {state: "COMPLETED", checkpoint_hash: "c".repeat(64), frontier_hash: "f".repeat(64), turn: 1, maintenance: { maintenance_quiescent: true }, failures:plan.products.filter((p: any) => p.result !== "PASS").map((p: any) => ({identity:p.identity,reason:p.reason})),
          jobs:plan.products.filter((p: any) => p.result === "PASS").map((p: any) => ({schema_version:"v2-segment-job-v1",root,identity:p.identity,previous_identity:null}))};
      }
      if (module.endsWith("v2_worker")) {
        if (["certifier-death","certificate-publication","checkpoint"].includes(fault)) throw new Error(fault);
        return {verdict:"PASS",certificate_hash:"a".repeat(64)};
      }
      const terminal = JSON.parse(await readFile(path.join(root,"v2-acquisition-terminal.json"),"utf8"));
      expect(terminal.result, JSON.stringify(terminal.failures)).toBe(baseline ? "PASS" : "FAIL");
      expect(terminal.failures.length > 0).toBe(!baseline);
      if (!baseline) {
        const expected = fault.startsWith("SIG") || fault==="early-planned-cutoff" ? "CAPTURE_INTERRUPTED" : fault.endsWith("required-hour-missing") ? "MISSING_PRODUCT_BARRIER"
          : ["binance-disconnect","okx-disconnect","deribit-poll","deribit-disconnect","hyperliquid-missing"].includes(fault) ? "PRODUCER_FAILED" : fault;
        expect(terminal.failures.some((reason: string) => reason.includes(expected))).toBe(true);
      }
      return {result:terminal.result};
    });
    try {
      expect(await runV2Capture(root,"fault",100)).toEqual({result:baseline?"PASS":"FAIL"});
      expect(coinbase.runCoinbaseCapture).toHaveBeenCalledTimes(qualifyCoinbase ? 1 : 0);
      if (fault === "hourly-maintenance-turns") expect(maintenanceTurns).toBe(3);
      if (fault === "V2_PREPARATION_TURN_BOUND_REACHED") expect(maintenanceTurns).toBe(128);
    }
    finally { await rm(directory,{recursive:true,force:true}); }
  });
afterEach(() => { vi.restoreAllMocks(); vi.clearAllMocks(); });

test("process recovery resumes a durable independent scope once and retains missing peer failure", async () => {
  const root = await mkdtemp(path.join(os.tmpdir(), "v2-scoped-recovery-"));
  const identity = { run_id: "recover", venue: "hyperliquid", source: "hyperliquid-public", product: "market_state",
    capability: "LEVERAGE_STATE", instrument: "BTC", start_ms: 0, end_ms: 3600000 };
  const peer = { ...identity, venue: "deribit", source: "deribit-public", product: "option_trade" };
  const scope = sha256(canonicalJson([sha256(canonicalJson(identity))]));
  const folder = path.join(root, "hours/0/scopes", scope);
  await mkdir(folder, { recursive: true });
  const { writeFile } = await import("node:fs/promises");
  await writeFile(path.join(root, "v2-run-contract.json"), JSON.stringify({ commit_sha: "a".repeat(40), expected_segments: [identity, peer] }));
  await writeFile(path.join(folder, "plan.json"), JSON.stringify({ hour_start: 0, plan_scope: scope, products: [{ identity }] }));
  let executions = 0;
  vi.spyOn(PythonBridge.prototype, "runModule").mockImplementation(async (module, args) => {
    if (args[0] === "turn") {
      expect(args[4]).toBe(path.join(folder, "plan.json"));
      return { state: "COMPLETED", checkpoint_hash: "c".repeat(64), frontier_hash: "f".repeat(64), turn: 1,
        maintenance: { maintenance_quiescent: true }, failures: [], jobs: [{ schema_version: "v2-segment-job-v1", root, identity, previous_identity: null }] };
    }
    expect(module.endsWith("v2_worker")).toBe(true);
    if (args[0] === "inspect") return { state: "COMPLETED", certificate_hash: "a".repeat(64) };
    executions++;
    return { verdict: "PASS", certificate_hash: "a".repeat(64) };
  });
  try {
    for (let attempt = 0; attempt < 2; attempt++) {
      const result = await recoverV2Capture(root);
      expect(result.result).toBe("FAIL");
      expect(result.failures).toContain("MISSING_DURABLE_INPUT_PLAN");
    }
    expect(executions).toBe(1);
  } finally { await rm(root, { recursive: true, force: true }); }
});

test.each(["v2-producer-barrier-v1", "v2-producer-barrier-v2"].flatMap(schema => [false, true].map(late => ({ schema, late }))))(
  "sealed healthy hours progress offline beside a stalled producer ($schema, late=$late)", async ({ schema, late }) => {
  const directory = await mkdtemp(path.join(os.tmpdir(), "v2-offline-")), root = path.join(directory, "capture");
  const HOUR = 3_600_000, boundary = Math.floor(Date.now()/HOUR)*HOUR;
  let now = boundary-100;
  vi.spyOn(Date, "now").mockImplementation(() => now);
  const identities = [boundary-HOUR, boundary].flatMap(start_ms => [
    { venue: "hyperliquid", product: "market_state", capability: "LEVERAGE_STATE" },
    { venue: "deribit", product: "option_trade", capability: "DERIVATIVES_STATE" }
  ].map(product => ({ ...product, instrument: "BTC", run_id: "offline", source: `${product.venue}-public`, start_ms, end_ms: start_ms+HOUR })));
  const certified: number[] = [], plans: any[] = [];
  vi.spyOn(PythonBridge.prototype, "runModule").mockImplementation(async (module, args) => {
    if (args[0] === "init") return { expected_segments: identities, contract_hash: "fixture" };
    if (args[0] === "turn") {
      const plan = JSON.parse(await readFile(args[4]!, "utf8")); plans.push(plan);
      expect(plan.products).toHaveLength(1);
      expect(plan.plan_scope).toMatch(/^[a-f0-9]{64}$/);
      return { state: "COMPLETED", checkpoint_hash: "c".repeat(64), frontier_hash: "f".repeat(64), turn: 1,
        maintenance: { maintenance_quiescent: true },
        failures: plan.products.filter((p: any) => p.result === "FAIL").map((p: any) => ({ identity: p.identity, reason: p.reason })),
        jobs: plan.products.filter((p: any) => p.result === "PASS").map((p: any) => ({ schema_version: "v2-segment-job-v1", root, identity: p.identity, previous_identity: null })) };
    }
    if (module.endsWith("v2_worker")) {
      certified.push(JSON.parse(await readFile(args[2]!, "utf8")).identity.start_ms);
      return { verdict: "PASS", certificate_hash: "a".repeat(64) };
    }
    const terminal = JSON.parse(await readFile(path.join(root, "v2-acquisition-terminal.json"), "utf8"));
    expect(terminal.result).toBe("FAIL");
    expect(terminal.failures.filter((reason: string) => reason.includes("AssertionError") || reason.includes("immutable target"))).toEqual([]);
    expect(terminal.failures.some((reason: string) => reason.startsWith("LATE_FACT_AFTER_BARRIER"))).toBe(late);
    return { result: "FAIL" };
  });
  vi.spyOn(Supervisor.prototype, "runBounded").mockImplementation(async (_id, _duration, _bound, hooks) => {
    for (const hour of [boundary-HOUR, boundary]) {
      now = hour+HOUR;
      const receipt = { schema_version: schema, producer: "hyperliquid", hour_start_ms: hour,
        through_ms: now, published_ms: now, result: "PASS", durable_barrier: "PASS" };
      await hooks!.on_barrier!(receipt); await hooks!.on_barrier!(receipt);
      // The real preparation guardian and durable plan writes can exceed 1s on hosted runners.
      await vi.waitFor(() => expect(certified).toContain(hour), { timeout: 10_000 });
      await vi.waitFor(async () => {
        const status = JSON.parse(await readFile(path.join(root, "scheduling.json"), "utf8"));
        expect(status.products.some((p: any) => p.identity.venue === "deribit" && p.state === "WAITING_FOR_SAFE_SEAL"
          && p.reason === "MISSING_PRODUCER_MARKER")).toBe(true);
        expect(status.products.find((p: any) => p.identity.venue === "deribit" && p.identity.start_ms === hour).waiting_since_ms).toBe(now);
      }, { timeout: 10_000 });
    }
    if (late) hooks!.on_event!({ schema_version: "workstation-source-fact-v2", venue: "hyperliquid", source_family: "market_state",
      symbol: "BTC", available_time: new Date(boundary-1).toISOString() } as any, 0);
    expect(plans).toHaveLength(2); // Missing peers have neither been frozen nor failed by a timeout.
    return { state: "HEALTHY" } as any;
  });
  vi.spyOn(L2CaptureRun.prototype, "run").mockImplementation(async function(this: L2CaptureRun) {
    await this.hooks!.before_finalize!();
    return { capture_result: "PASS", maintenance_result: "PASS" } as any;
  });
  try {
    await runV2Capture(root, "offline", HOUR+100, schema);
    expect(certified).toHaveLength(2);
    expect(plans).toHaveLength(4);
  } finally { await rm(directory, { recursive: true, force: true }); }
}, 30_000);

test("fresh run leaf stays driver-owned and two concurrent creators cannot reuse it", async () => {
  const parent = await mkdtemp(path.join(os.tmpdir(), "leaf-"));
  const base = path.join(parent, "base"), root = path.join(base, "s-0123456789abcdef");
  const source = vi.spyOn(Supervisor.prototype, "runBounded");
  const l2 = vi.spyOn(L2CaptureRun.prototype, "run");
  const ws = vi.spyOn(globalThis, "WebSocket");
  const bridge = vi.spyOn(PythonBridge.prototype, "runModule").mockImplementation(async (_module, args) => {
    expect(args[0]).toBe("init");
    throw new Error("OFFLINE_STOP_AT_INIT"); // No factual worker or native contract.
  });
  try {
    await expect(runV2Capture(root, "s-0123456789abcdef", 1)).rejects.toMatchObject({ code: "ENOENT" });
    expect(bridge).not.toHaveBeenCalled();
    await mkdir(base); // Harness-owned parent; final leaf remains absent.
    const results = await Promise.allSettled([0, 1].map(() => runV2Capture(root, "s-0123456789abcdef", 1)));
    const errors = results.map(result => result.status === "rejected" ? result.reason : null);
    expect(errors.filter(error => error?.code === "EEXIST")).toHaveLength(1);
    expect(errors.filter(error => error?.message === "OFFLINE_STOP_AT_INIT")).toHaveLength(1);
    expect(bridge).toHaveBeenCalledTimes(1);
    for (const spy of [source, l2, ws]) expect(spy).not.toHaveBeenCalled();
  } finally { await rm(parent, { recursive: true, force: true }); }
});

test("24H admission preserves the exact contract interval and rejects over 24H before capture", async () => {
  const directory = await mkdtemp(path.join(os.tmpdir(), "v2-duration-"));
  const root = path.join(directory, "capture");
  const bridge = vi.spyOn(PythonBridge.prototype, "runModule").mockImplementation(async (_module, args) => {
    expect(args[0]).toBe("init");
    const input = JSON.parse(await readFile(path.join(root, "init.json"), "utf8"));
    expect(input.end_ms - input.start_ms).toBe(86_400_000);
    throw new Error("OFFLINE_ADMISSION_CHECK");
  });
  try {
    await expect(runV2Capture(root, "over-24h", 86_400_001)).rejects.toThrow("at most 24 hours");
    expect(bridge).not.toHaveBeenCalled();
    await expect(runV2Capture(root, "fresh-24h", 86_400_000)).rejects.toThrow("OFFLINE_ADMISSION_CHECK");
    expect(bridge).toHaveBeenCalledTimes(1);
  } finally { await rm(directory, { recursive: true, force: true }); }
});

test("production orchestration continues N+1 landing after N certification fails", async () => {
  const directory = await mkdtemp(path.join(os.tmpdir(), "v2-hour-failure-"));
  const root = path.join(directory, "capture");
  const boundary = Math.floor(Date.now()/3_600_000)*3_600_000;
  let now = boundary-100, failed = false, collectedAfterFailure = false;
  vi.spyOn(Date, "now").mockImplementation(() => now);
  const identities = [boundary-3_600_000,boundary].map(start_ms => ({ run_id: "failure", venue: "binance",
    source: "binance-public", capability: "MBP_L2", product: "perpetual_l2", instrument: "BTCUSDT", start_ms, end_ms: start_ms+3_600_000 }));
  // Isolate orchestration; real Parquet/certificate crash recovery is tested in
  // test_v2_recovery.py. This bridge injects one child failure, not a venue failure.
  vi.spyOn(PythonBridge.prototype, "runModule").mockImplementation(async (module, args) => {
    if (args[0] === "init") return { expected_segments: identities, contract_hash: "contract" };
    if (args[0] === "turn") {
      const plan = JSON.parse(await readFile(args[4]!, "utf8"));
      expect(plan.products[0].counts).toEqual({ raw: 1, normalized: 1, persisted: 1 });
      return {state: "COMPLETED", checkpoint_hash: "c".repeat(64), frontier_hash: "f".repeat(64), turn: 1, maintenance: { maintenance_quiescent: true }, failures: [], jobs: [{ schema_version: "v2-segment-job-v1", root, identity: plan.products[0].identity, previous_identity: null }] };
    }
    if (module.endsWith("v2_worker")) {
      const job = JSON.parse(await readFile(args[2]!, "utf8"));
      if (job.identity.start_ms < boundary) { failed = true; throw new Error("INJECTED_CERTIFIER_EXIT"); }
      return { verdict: "PASS", certificate_hash: "b".repeat(64) };
    }
    const terminal = JSON.parse(await readFile(path.join(root,"v2-acquisition-terminal.json"),"utf8"));
    expect(terminal.result).toBe("FAIL");
    expect(terminal.certification).toMatchObject({ failed_segments: 1, completed_segments: 1, pending_segments: 1 });
    return { result: "FAIL" };
  });
  vi.spyOn(Supervisor.prototype,"runBounded").mockResolvedValue({ state: "HEALTHY" } as any);
  vi.spyOn(L2CaptureRun.prototype,"run").mockImplementation(async function (this: L2CaptureRun) {
    const fact = (ordinal: string) => ({ schema_version: "exact-l2-frame-v1", venue: "binance", symbol: "BTCUSDT",
      venue_symbol: "BTCUSDT", stream_ordinal: ordinal, available_time: now, source_frame_id: ordinal, fact_content_hash: ordinal });
    await this.hooks!.on_landed([fact("1")] as any, { batch_id: "before" });
    now = boundary;
    await this.hooks!.on_barrier({ schema_version: "v2-producer-barrier-v1", producer: "binance:MBP_L2",
      through_ms: now, published_ms: now, result: "PASS", durable_barrier: "PASS" });
    await vi.waitFor(() => expect(failed).toBe(true));
    now = boundary+1;
    await this.hooks!.on_landed([fact("2")] as any, { batch_id: "after" });
    collectedAfterFailure = true;
    now = boundary+300;
    await this.hooks!.on_barrier({ schema_version: "v2-producer-barrier-v1", producer: "binance:MBP_L2",
      through_ms: now, published_ms: now, result: "PASS", durable_barrier: "PASS" });
    return { capture_result: "PASS", maintenance_result: "PASS" } as any;
  });
  try {
    expect(await runV2Capture(root,"failure",400)).toMatchObject({ result: "FAIL" });
    expect(collectedAfterFailure).toBe(true);
  } finally { await rm(directory,{ recursive:true,force:true }); }
});

test("dead Trade producer closes failed hours while same-venue L2 and independent peers continue", async () => {
  const directory = await mkdtemp(path.join(os.tmpdir(), "v2-peer-")), root = path.join(directory, "capture");
  const boundary = Math.floor(Date.now()/3_600_000)*3_600_000;
  let now = boundary - 100;
  vi.spyOn(Date, "now").mockImplementation(() => now);
  const identities = [boundary - 3_600_000, boundary].flatMap(start_ms => [
    { venue: "binance", capability: "TRADE_TAPE", product: "perpetual_trades", instrument: "BTCUSDT" },
    { venue: "binance", capability: "MBP_L2", product: "perpetual_l2", instrument: "BTCUSDT" },
    { venue: "hyperliquid", capability: "MARKET_STATE", product: "market_state", instrument: "BTC" }
  ].map(product => ({ ...product, run_id: "peers", source: `${product.venue}-public`, start_ms, end_ms: start_ms + 3_600_000 })));
  let failed!: () => void, continuePeer!: () => void;
  const failurePublished = new Promise<void>(resolve => { failed = resolve; });
  const peerContinues = new Promise<void>(resolve => { continuePeer = resolve; });
  const barrier = (producer: string) => ({ schema_version: "v2-producer-barrier-v1", producer,
    through_ms: now, published_ms: now, result: "PASS", durable_barrier: "PASS" });
  const plans: any[] = [];
  vi.spyOn(PythonBridge.prototype, "runModule").mockImplementation(async (module, args) => {
    if (args[0] === "init") return { expected_segments: identities, contract_hash: "contract" };
    if (args[0] === "turn") {
      const plan = JSON.parse(await readFile(args[4]!, "utf8")); plans.push(plan);
      const lost = plan.products.filter((p: any) => p.result !== "PASS");
      expect(lost.length).toBeLessThanOrEqual(1);
      if (lost.length) {
        expect(lost[0].reason).toBe("binance:TRADE_TAPE:WORKER_FAILED");
        expect(lost[0].producer_receipt).toBeNull();
      }
      return { state: "COMPLETED", checkpoint_hash: "c".repeat(64), frontier_hash: "f".repeat(64), turn: 1,
        maintenance: { maintenance_quiescent: true }, jobs: [], failures: lost.map((p: any) => ({ identity: p.identity, reason: p.reason })) };
    }
    if (module.endsWith("v2_worker")) throw new Error("uncertified Trade must not run a certifier");
    const terminal = JSON.parse(await readFile(path.join(root, "v2-acquisition-terminal.json"), "utf8"));
    expect(terminal.result).toBe("FAIL");
    return { result: terminal.result };
  });
  const stop = vi.spyOn(Supervisor.prototype, "gracefulStop"), stopL2 = vi.spyOn(L2CaptureRun.prototype, "requestStop");
  vi.spyOn(Supervisor.prototype, "runBounded").mockImplementation(async (_id, _duration, _bound, hooks) => {
    await hooks!.on_worker_terminal_failure!({ venue: "binance", market_type: "perp", events: 0,
      coverage: { result: "FAIL" }, terminal_failure: { reason: "BACKPRESSURE_ABORT" } } as any);
    const failure = JSON.parse(await readFile(path.join(root, "producer-failures/binance-perp.json"), "utf8"));
    expect(failure).toMatchObject({ producer: "binance:TRADE_TAPE", result: "FAIL" });
    now = boundary;
    await hooks!.on_barrier!(barrier("hyperliquid"));
    failed();
    await peerContinues;
    now = boundary + 100;
    await hooks!.on_barrier!(barrier("hyperliquid"));
    return { state: "DEGRADED" } as any;
  });
  vi.spyOn(L2CaptureRun.prototype, "run").mockImplementation(async function(this: L2CaptureRun) {
    await failurePublished;
    await this.hooks!.on_barrier(barrier("binance:MBP_L2"));
    await vi.waitFor(() => expect(plans).toHaveLength(2));
    expect(now).toBe(boundary); // First hour closed before the remaining workers finish.
    continuePeer();
    await peerContinues;
    now = boundary + 100;
    await this.hooks!.on_barrier(barrier("binance:MBP_L2"));
    await this.hooks!.before_finalize!();
    return { capture_result: "PASS", maintenance_result: "PASS" } as any;
  });
  try {
    expect(await runV2Capture(root, "peers", 200)).toEqual({ result: "FAIL" });
    expect(plans).toHaveLength(4);
    expect(plans.flatMap(plan => plan.products.filter((p: any) => p.result === "FAIL"))).toHaveLength(2);
    expect(stop).not.toHaveBeenCalled(); expect(stopL2).not.toHaveBeenCalled();
  } finally { await rm(directory, { recursive: true, force: true }); }
});

test("v2 capture binds schema and closes each hour from its own receipt after recovery", async () => {
  const directory = await mkdtemp(path.join(os.tmpdir(), "v2-isolation-")), root = path.join(directory, "capture");
  const HOUR = 3_600_000, boundary = Math.floor(Date.now()/HOUR)*HOUR;
  let now = boundary + 1;
  vi.spyOn(Date, "now").mockImplementation(() => now);
  const identities = [boundary, boundary+HOUR].map(start_ms => ({ run_id: "isolation", venue: "binance", source: "binance-public",
    capability: "MBP_L2", product: "perpetual_l2", instrument: "BTCUSDT", start_ms, end_ms: start_ms+HOUR }));
  const plans: any[] = [];
  vi.spyOn(Supervisor.prototype, "runBounded").mockImplementation(async (_id, _duration, _bound, options) => {
    expect(options!.barrier_schema).toBe("v2-producer-barrier-v2");
    return { state: "HEALTHY" } as any;
  });
  vi.spyOn(L2CaptureRun.prototype, "run").mockImplementation(async function (this: L2CaptureRun) {
    expect(this.hooks!.barrier_schema).toBe("v2-producer-barrier-v2");
    for (const [index, identity] of identities.entries()) {
      now = identity.end_ms;
      await this.hooks!.on_barrier({ schema_version: "v2-producer-barrier-v2", producer: "binance:MBP_L2",
        hour_start_ms: identity.start_ms, through_ms: now, published_ms: now, result: index ? "PASS" : "FAIL", durable_barrier: "PASS" });
    }
    await this.hooks!.before_finalize!();
    return { capture_result: "FAIL", maintenance_result: "PASS" } as any;
  });
  vi.spyOn(PythonBridge.prototype, "runModule").mockImplementation(async (module, args) => {
    if (args[0] === "init") {
      expect(JSON.parse(await readFile(path.join(root, "init.json"), "utf8")).producer_barrier_schema).toBe("v2-producer-barrier-v2");
      return { expected_segments: identities, contract_hash: "fixture" };
    }
    if (args[0] === "turn") {
      const plan = JSON.parse(await readFile(args[4]!, "utf8")); plans.push(plan);
      return { state: "COMPLETED", checkpoint_hash: "c".repeat(64), frontier_hash: "f".repeat(64), turn: 1,
        maintenance: { maintenance_quiescent: true }, jobs: [], failures: [] };
    }
    if (module.endsWith("v2_pipeline")) return { result: "FAIL" };
    throw new Error("unexpected test bridge call");
  });
  try {
    expect(await runV2Capture(root, "isolation", 2*HOUR-1, "v2-producer-barrier-v2")).toEqual({ result: "FAIL" });
    expect(plans.map(p => p.products[0].result)).toEqual(["FAIL", "PASS"]);
    expect(plans[0].products[0].producer_receipt).not.toBe(plans[1].products[0].producer_receipt);
  } finally { await rm(directory, { recursive: true, force: true }); }
});

// Exercise real polling with contract publication slower than a polling interval.
test.each([1,3])("daily run rollover preserves the one producer session and strict boundary event routing (%s boundaries)", async boundaries => {
  const lease = await import("../src/continuous-deadline.js");
  const DAY=86_400_000,HOUR=3_600_000;
  const day=20*DAY;let now=day+DAY-1;
  vi.spyOn(Date,"now").mockImplementation(()=>now);
  vi.spyOn(lease,"continuousDeadline").mockReturnValue(()=>day+(boundaries+3)*DAY);
  const directory=await mkdtemp(path.join(os.tmpdir(),"v2-continuous-")),root=path.join(directory,"capture");
  const plans:any[]=[];
  const identity=(hour:number)=>({run_id:"continuous",venue:"binance",source:"binance-public",capability:"TRADE_TAPE",
    product:"perpetual_trades",instrument:"BTCUSDT",schema_version:"v1",source_contract_version:"v1",start_ms:hour,end_ms:hour+HOUR});
  const first=identity(day+DAY-HOUR);
  const selected=[first,...Array.from({length:boundaries},(_,i)=>identity(day+(i+1)*DAY))];
  const admittedDays=new Set<number>();
  let release!:()=>void;
  const done=new Promise<void>(resolve=>{release=resolve;});
  const raw=vi.spyOn(Supervisor.prototype,"runBounded").mockImplementation(async (_id,_duration,_bound,hooks)=>{
    const emit=async(at:number)=>{
      const event={venue:"binance",instrument_id:"BTCUSDT",available_time:new Date(at).toISOString(),schema_version:"trade-v1",symbol:"BTCUSDT",source_event_key:String(at)} as any;
      hooks!.on_event!(event,1);
      await hooks!.on_batch_landed!({records:[event],landing:{spool_batch_id:String(at),files:[]} as any,batch:{} as any,landing_latency_ms:0});
    };
    try {
      for (const [index,item] of selected.entries()) {
        await vi.waitFor(()=>expect(admittedDays.has(Math.floor(item.start_ms/DAY)*DAY)).toBe(true),{timeout:5000});
        now=index===0 ? day+DAY-1 : item.start_ms;
        await emit(now);
        now=item.end_ms;
        await hooks!.on_barrier!({schema_version:"v2-producer-barrier-v2",producer:"binance:TRADE_TAPE",hour_start_ms:item.start_ms,
          through_ms:now,published_ms:now,result:"PASS",durable_barrier:"PASS"});
      }
      return {state:"HEALTHY"} as any;
    } finally { release(); }
  });
  const l2=vi.spyOn(L2CaptureRun.prototype,"run").mockImplementation(async function(this:L2CaptureRun){
    await done;await this.hooks!.before_finalize!();return {capture_result:"PASS",maintenance_result:"PASS"} as any;
  });
  vi.spyOn(PythonBridge.prototype,"runModule").mockImplementation(async (_module,args)=>{
    if(args[0]==="continuous-contract") {
      const value=JSON.parse(await readFile(args[4]!,"utf8")),start=value.day_ms;
      if (start===day+2*DAY) await new Promise(resolve=>setTimeout(resolve,1200));
      // Let the caller register the returned contract and its ledgers before advancing the test clock.
      setImmediate(()=>admittedDays.add(start));
      return {expected_segments:[start===day?first:identity(start)],contract_hash:String(start),start_ms:start,end_ms:start+DAY};
    }
    if(args[0]==="continuous-boundary") return {result:"PENDING"};
    if(args[0]==="turn") {
      plans.push(JSON.parse(await readFile(args[4]!,"utf8")));
      return {state:"COMPLETED",checkpoint_hash:"c".repeat(64),frontier_hash:"f".repeat(64),turn:1,maintenance:{maintenance_quiescent:true},jobs:[],failures:[]};
    }
    throw new Error(`unexpected bridge ${args[0]}`);
  });
  try {
    const result=await runV2Capture(root,"continuous",DAY,"v2-producer-barrier-v2");
    expect(result.result).toBe("STOPPED_WITH_EVIDENCE");
    expect(raw).toHaveBeenCalledTimes(1);expect(l2).toHaveBeenCalledTimes(1);
    const landed=plans.filter(p=>p.products[0].counts.persisted>0);
    expect(landed).toHaveLength(selected.length);
    expect(landed.map(p=>p.products[0].counts)).toEqual(selected.map(()=>({raw:1,normalized:1,persisted:1})));
    expect(landed.map(p=>p.contract_hash)).toEqual(selected.map(i=>String(Math.floor(i.start_ms/DAY)*DAY)));
    expect(landed.map(p=>p.products[0].result)).toEqual(selected.map(()=>"PASS"));
    expect(result.failures).not.toContain("CAPTURE_INTERRUPTED");
  } finally {await rm(directory,{recursive:true,force:true});}
}, 15_000);

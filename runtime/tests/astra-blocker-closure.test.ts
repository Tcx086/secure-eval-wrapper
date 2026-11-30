import { spawnSync } from "node:child_process";
import { EventEmitter } from "node:events";
import { mkdtemp, mkdir, readFile, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import { PassThrough } from "node:stream";
import { pathToFileURL } from "node:url";
import { afterEach, expect, it, vi } from "vitest";
import { configIdentity } from "../src/config.js";
import { L2CaptureRun } from "../src/l2-capture.js";
import { LandingCoordinator } from "../src/landing.js";
import { runMicrostructureCapture } from "../src/microstructure-capture.js";
import { ProcessOwner } from "../src/process-owner.js";
import { PythonBridge } from "../src/python-bridge.js";
import { finalReadiness } from "../src/readiness.js";
import { Supervisor } from "../src/supervisor.js";
import { testConfig, testL2Config, trade } from "./helpers.js";

afterEach(() => vi.restoreAllMocks());
const binding = { run_id: "sequence", commit_sha: "a".repeat(40), dataset_identity: "d", capture_report_identity: "c" };
const replay = { ...binding, result: "PASS" };
const memory = { ...binding, criteria: "bounded-rss-v1", samples: 2, peak_rss_bytes: 100, rss_limit_bytes: 200, coverage_complete: true, result: "PASS" };

async function profile() {
  const scratch = await mkdtemp(path.join(tmpdir(), "astra-closure-"));
  const l2 = await testL2Config(scratch);
  const trades = testConfig(scratch);
  trades.reconnect = { delays_ms: [1], max_delay_ms: 1, max_restarts_per_hour: 100, cooldown_ms: 1, terminal_failures: 3 };
  trades.config_identity = configIdentity({ ...trades });
  const config = JSON.parse(await readFile("config/microstructure-capture-v1.json", "utf8"));
  config.l2_config = "l2.json"; config.trade_config = "trades.json";
  await writeFile(path.join(scratch, "l2.json"), JSON.stringify(l2));
  await writeFile(path.join(scratch, "trades.json"), JSON.stringify(trades));
  const file = path.join(scratch, "profile.json");
  await writeFile(file, JSON.stringify(config));
  return { scratch, l2, file };
}

it("NEW-P0-01: real OKX mismatch -> recovery -> LIVE cannot pass any readiness gate", async () => {
  const setup = await profile();
  // Execute the production modules in their own workspace, exactly as a worker does.
  const kernel = spawnSync(process.execPath, ["--import", import.meta.resolve("tsx"), "--input-type=module", "-e", `
    import { normalizeOkxBook } from './apps/collector/src/ws/l2/normalizers.ts';
    import { OkxL2Reconstructor } from './apps/collector/src/ws/l2/reconstructors.ts';
    const book = new OkxL2Reconstructor();
    const events = [[10,-1,'snapshot'],[12,5,'update'],[20,-1,'snapshot']].map(([seqId,prevSeqId,action],i) => {
      const fact = normalizeOkxBook(JSON.stringify({arg:{channel:'books',instId:'BTC-USDT-SWAP'},action,
        data:[{bids:[['100','1']],asks:[['101','1']],ts:900,checksum:0,seqId,prevSeqId}]}),
        {cycleId:'c1',receivedTime:String(1000+i),availableTime:String(1001+i),localFrameOrdinal:String(i+1)});
      return {type:'fact',fact,result:book.apply(fact),exact_available_latency_ms:1,trusted_view_latency_ms:1};
    });
    console.log(JSON.stringify(events));
  `], { cwd: path.resolve("../workstation"), encoding: "utf8", windowsHide: true });
  expect(kernel.status, kernel.stderr).toBe(0);
  const events = JSON.parse(kernel.stdout);
  expect(events.map((event: any) => event.result.reason)).toEqual([null, "SEQUENCE_MISMATCH", null]);
  expect(events[2].result.trustAfter).toBe("LIVE");
  const parent: any = new L2CaptureRun(setup.l2, "real-sequence");
  for (const event of events) await parent.ingest(event);
  // Isolate the accounting contract: maintenance and all other source audits pass.
  parent.maintenanceResult = "PASS";
  for (const lane of parent.lanes.values()) parent.normalizationEvidence.finish(`${lane.venue}-${lane.symbol}`, 0);
  const l2 = parent.report();
  expect(l2.lanes.find((lane: any) => lane.venue === "okx" && lane.symbol === "BTCUSDT"))
    .toMatchObject({ sequence_mismatches: 1, final_trust_state: "LIVE" });
  vi.spyOn(L2CaptureRun.prototype, "run").mockResolvedValue(l2);
  const counts = Object.fromEntries(["binance", "okx", "bybit"].flatMap(venue => ["BTCUSDT", "ETHUSDT"].map(symbol => [`${venue}|perp|${symbol}|TRADE`, 1])));
  vi.spyOn(PythonBridge.prototype, "runModule").mockResolvedValue({ result: "PASS", rows_by_lane: counts });
  vi.spyOn(Supervisor.prototype, "runBounded").mockImplementation(async (_job, duration, _limit, options) => {
    for (const venue of ["binance", "okx", "bybit"] as const) for (const symbol of ["BTCUSDT", "ETHUSDT"]) {
      options!.on_event!({ ...trade(venue, 1, symbol), received_time: new Date().toISOString() }, 1);
    }
    await options!.on_batch_landed!({ landing: { rows_by_lane: counts } } as any);
    return { state: "HEALTHY", workers: ["binance", "okx", "bybit"].map(venue => ({ venue, market_type: "perp",
      coverage: { result: "PASS", requested_start: 0, requested_deadline: duration }, normalization_rejections: 0, normalization_evidence: { complete: true } })) } as any;
  });
  const combined = await runMicrostructureCapture(setup.file, "sequence", 1000);
  const final = finalReadiness(combined, binding, replay, memory);
  expect(combined.capture_result).toBe("PASS");
  for (const report of [l2, combined, final]) {
    expect.soft(report.accounting_result).toBe("FAIL");
    expect.soft(report.readiness_result).toBe("FAIL");
    expect.soft(report.readiness_blockers).toContain("SEQUENCE_INTEGRITY_FAILURE");
  }
  expect(final).toMatchObject({ replay_result: "PASS", memory_result: "PASS" });
  // Old/forged PASS summaries cannot bypass the downstream evidence check.
  for (const lanes of [undefined, null, [], [{}], [null], ...[1, -1, null, "0", NaN, Infinity, 0.5, undefined].map(sequence_mismatches => [{ sequence_mismatches }])]) {
    const invalid = finalReadiness({ ...combined, accounting_result: "PASS", l2: { lanes } }, binding, replay, memory);
    expect(invalid).toMatchObject({ readiness_result: "FAIL", readiness_blockers: expect.arrayContaining(["SEQUENCE_INTEGRITY_FAILURE"]) });
  }
});

it("P1-07: publishes real terminal worker failure while peers and L2 remain open", async () => {
  const setup = await profile();
  const root = path.join(setup.scratch, "microstructure-combined", "terminal");
  let releaseL2!: () => void;
  const l2Held = new Promise<void>(resolve => { releaseL2 = resolve; });
  let l2Completed = false;
  vi.spyOn(L2CaptureRun.prototype, "run").mockImplementation(async () => {
    await mkdir(path.join(root, "l2"), { recursive: true });
    await writeFile(path.join(root, "l2/status.json"), JSON.stringify({ capture_state: "RUNNING", updated_at: new Date().toISOString() }));
    await l2Held; l2Completed = true;
    return { result: "PASS", capture_result: "PASS" } as any;
  });
  vi.spyOn(console, "error").mockImplementation(() => {});
  const stopAll = vi.spyOn(ProcessOwner.prototype, "stopAllOwned");
  vi.spyOn(PythonBridge.prototype, "runModule").mockResolvedValue({ result: "PASS", rows_by_lane: {} });
  vi.spyOn(LandingCoordinator.prototype, "land").mockResolvedValue({ files: [], rows_by_lane: {}, watermarks_by_lane: {} } as any);
  const peers = new Map<string, () => void>();
  let supervisor: Supervisor | undefined;
  let supervisorCompleted = false;
  const runBounded = Supervisor.prototype.runBounded;
  vi.spyOn(Supervisor.prototype, "runBounded").mockImplementation(function (this: Supervisor, ...args) {
    return runBounded.apply(this, args).finally(() => { supervisorCompleted = true; });
  });
  vi.spyOn(Supervisor.prototype as any, "spawnWorkstationWorker").mockImplementation(function (this: Supervisor, ...args: any[]) {
    supervisor = this;
    const [venue, , , , attempt] = args;
    const child = Object.assign(new EventEmitter(), { stdout: new PassThrough(), stderr: new PassThrough() });
    const close = () => {
      child.stderr.write(JSON.stringify({ type: "session_report", report: { rejected_invalid_event: 0,
        session: { stopReason: venue === "binance" ? "connection_error" : "max_runtime_reached", venues: [{ connected: true, normalizationErrors: 0 }] } } }) + "\n");
      child.stdout.end(); child.stderr.end(); child.emit("close", 1, null);
    };
    setImmediate(() => {
      if (attempt === 1) child.stdout.write(JSON.stringify({ type: "event", event: trade(venue, 1) }) + "\n");
      if (venue === "binance" && attempt <= 3) close(); else peers.set(venue, close);
    });
    return { child, owned_pid: attempt };
  });
  let completed = false;
  const capture = runMicrostructureCapture(setup.file, "terminal", 60_000).finally(() => { completed = true; });
  try {
    await vi.waitFor(() => expect(supervisor?.workerResults().find(worker => worker.venue === "binance")?.terminal_state).toBe("TERMINAL_DEGRADED"), { timeout: 5000 });
    expect(supervisor!.workerResults().find(worker => worker.venue === "binance")).toMatchObject({ connected: true, events: 1 });
    await vi.waitFor(async () => {
      const live = JSON.parse((await readFile(path.join(root, "telemetry.jsonl"), "utf8")).trim().split("\n").at(-1)!);
      expect(live.trades).toMatchObject({ capture_result: "FAIL", capture_state: "CAPTURE_ABORTED", terminal_reason: "trade_worker_terminal" });
    }, { timeout: 5000 });
    const modelPath = pathToFileURL(path.resolve("../dashboard/lib/microstructure-model.mjs")).href;
    const { createMicrostructureModel } = await import(modelPath);
    expect(createMicrostructureModel({ runRoot: root }).build().run.status).toBe("TRADE_CAPTURE_FAILED_L2_RUNNING");
    expect(completed).toBe(false); expect(supervisorCompleted).toBe(false); expect(l2Completed).toBe(false);
    await vi.waitFor(() => expect(supervisor!.workerResults().find(worker => worker.venue === "binance")!.attempts).toBeGreaterThan(3));
    expect(peers.size).toBeGreaterThanOrEqual(2); expect((supervisor as any).streams.size).toBeGreaterThanOrEqual(2);
    expect((supervisor as any).stopping).toBe(false); expect(stopAll).not.toHaveBeenCalled();
    await expect(readFile(path.join(root, "trade-report.json"))).rejects.toMatchObject({ code: "ENOENT" });
    const diagnostics = (await readFile(path.join(root, "trade-source-diagnostics.jsonl"), "utf8")).trim().split("\n").map(line => JSON.parse(line));
    expect(diagnostics.filter(event => event.type === "WORKER_TERMINAL_FAILURE")).toHaveLength(1);
  } finally {
    supervisor?.gracefulStop();
    for (const close of peers.values()) close();
    releaseL2(); await capture;
  }
  // All nonhealthy terminal workers publish once; later settlement preserves the first failure.
  const diagnostics = (await readFile(path.join(root, "trade-source-diagnostics.jsonl"), "utf8")).trim().split("\n").map(line => JSON.parse(line));
  expect(diagnostics.filter(event => event.type === "WORKER_TERMINAL_FAILURE").map(event => event.venue).sort()).toEqual(["binance", "bybit", "okx"]);
  expect((await capture).trades.terminal_reason).toBe("trade_worker_terminal");
  expect(stopAll).not.toHaveBeenCalled();
}, 15_000);

it.each([false, true])("preserves healthy completion and pipeline-fatal publication (landing failure: %s)", async (failLanding) => {
  const scratch = await mkdtemp(path.join(tmpdir(), "astra-supervisor-"));
  const config = testConfig(scratch);
  config.specialized_workers = [];
  await mkdir(config.paths.database_root, { recursive: true });
  let clock = Date.now();
  const start = clock, deadline = start + 1000;
  vi.spyOn(Date, "now").mockImplementation(() => clock);
  vi.spyOn(console, "error").mockImplementation(() => {});
  const owner = new ProcessOwner("astra-lifecycle");
  const stop = vi.spyOn(owner, "stopAllOwned");
  const landing = new LandingCoordinator(config, new PythonBridge(config, owner));
  vi.spyOn(landing, "land").mockImplementation(async () => {
    if (failLanding) throw new Error("injected landing failure");
    return { files: [], rows_by_lane: {}, watermarks_by_lane: {} } as any;
  });
  const supervisor = new Supervisor(config, landing, owner);
  vi.spyOn(supervisor as any, "spawnWorkstationWorker").mockImplementation((...args: any[]) => {
    const child = Object.assign(new EventEmitter(), { stdout: new PassThrough(), stderr: new PassThrough() });
    setImmediate(() => {
      child.stdout.write(JSON.stringify({ type: "event", event: trade(args[0], 1) }) + "\n");
      clock = deadline;
      child.stderr.write(JSON.stringify({ type: "session_report", report: { rejected_invalid_event: 0,
        session: { stopReason: "max_runtime_reached", startedAt: new Date(start).toISOString(), finishedAt: new Date(deadline).toISOString(),
          durationMs: 1000, venues: [{ connected: true, normalizationErrors: 0 }] } } }) + "\n");
      child.stdout.end(); child.stderr.end(); child.emit("close", 0, null);
    });
    return { child, owned_pid: 1 };
  });
  const terminal = vi.fn(), fatal = vi.fn(async () => {});
  const result = supervisor.runBounded("contract", 1000, 1000, { on_worker_terminal_failure: terminal, on_fatal: fatal, acknowledge_after_landing: true });
  if (failLanding) {
    await expect(result).rejects.toThrow("injected landing failure");
    expect(fatal).toHaveBeenCalledOnce(); expect(stop).toHaveBeenCalledOnce();
  } else {
    expect((await result).state).toBe("HEALTHY");
    expect(fatal).not.toHaveBeenCalled(); expect(stop).not.toHaveBeenCalled();
  }
  expect(supervisor.workerResults().every(worker => worker.terminal_state === "COMPLETED" && worker.coverage?.result === "PASS")).toBe(true);
  expect(terminal).not.toHaveBeenCalled();
  const telemetry=JSON.parse(await readFile(path.join(config.paths.state_root,'source-telemetry.json'),'utf8'));
  expect(telemetry.run_id).toBe('contract');
  expect(telemetry.state).toBe(failLanding ? 'FAILED' : 'STOPPED');
  expect(telemetry.lanes.reduce((n:number,l:any)=>n+l.received,0)).toBeGreaterThan(0);
  expect(telemetry.lanes.reduce((n:number,l:any)=>n+l.persisted,0)).toBe(failLanding ? 0 : telemetry.lanes.reduce((n:number,l:any)=>n+l.received,0));
  expect(Boolean(telemetry.write_failure)).toBe(failLanding);
});

it.each([1, 101])("bounds producer clock skew and waits for the durable frontier (%s ms)", async ahead => {
  const scratch = await mkdtemp(path.join(tmpdir(), "barrier-clock-"));
  const config = testConfig(scratch);
  config.specialized_workers = [];
  config.required_lanes = ["binance|perp|BTCUSDT|TRADE"];
  await mkdir(config.paths.database_root, { recursive: true });
  let clock = Date.now();
  const start = clock, through = start + 1000;
  vi.spyOn(Date, "now").mockImplementation(() => clock);
  vi.spyOn(console, "error").mockImplementation(() => {});
  const owner = new ProcessOwner("barrier-clock");
  const supervisor = new Supervisor(config, new LandingCoordinator(config, new PythonBridge(config, owner)), owner);
  vi.spyOn(supervisor as any, "spawnWorkstationWorker").mockImplementation(() => {
    const child = Object.assign(new EventEmitter(), { stdout: new PassThrough(), stderr: new PassThrough() });
    setImmediate(() => {
      clock = through - ahead;
      child.stdout.write(JSON.stringify({ type: "hourly_barrier", schema_version: "v2-producer-barrier-v1",
        producer: "binance:TRADE_TAPE", through_ms: through, published_ms: through, result: "PASS" }) + "\n");
      child.stdout.end(); child.stderr.end(); child.emit("close", 0, null);
      setTimeout(() => { clock = through; }, 0);
    });
    return { child, owned_pid: 1 };
  });
  const barrier = vi.fn(async (receipt: Record<string, unknown>) => {
    expect(Date.now()).toBeGreaterThanOrEqual(Number(receipt.through_ms));
    expect(receipt.durable_barrier).toBe("PASS");
  });
  const result = supervisor.runBounded("clock", 1000, 1000, { on_barrier: barrier });
  if (ahead > 100) { await expect(result).rejects.toThrow("invalid producer barrier"); expect(barrier).not.toHaveBeenCalled(); }
  else { await result; expect(barrier).toHaveBeenCalledOnce(); }
});

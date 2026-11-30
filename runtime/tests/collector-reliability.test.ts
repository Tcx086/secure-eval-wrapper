import { EventEmitter } from "node:events";
import { PassThrough } from "node:stream";
import { mkdir, mkdtemp, readFile, readdir, rm } from "node:fs/promises";
import { setImmediate as yieldTurn } from "node:timers/promises";
import path from "node:path";
import os from "node:os";
import { afterEach, expect, it, vi } from "vitest";
import { SpoolStore } from "../src/spool.js";
import { canonicalJson, sha256 } from "../src/identity.js";
import { Supervisor } from "../src/supervisor.js";
import { LandingCoordinator } from "../src/landing.js";
import { PythonBridge } from "../src/python-bridge.js";
import { ProcessOwner } from "../src/process-owner.js";
import { testConfig, trade } from "./helpers.js";
import { pathToFileURL } from "node:url";

// Synthetic pipe/storage fixtures must not consult the host's production mount contract.
vi.mock("../src/path-admission.js", async original => ({
  ...await original<typeof import("../src/path-admission.js")>(), admitWriterPaths: () => {}
}));

const roots: string[] = [];
async function scratch() { const root = await mkdtemp(path.join(os.tmpdir(), "reliable-")); roots.push(root); return root; }
afterEach(async () => { vi.restoreAllMocks(); for (const root of roots.splice(0)) await rm(root, { recursive: true, force: true }); });

it("50k-row spool yields to consumers, preserves canonical bytes/hash, and enforces capacity before commit", async () => {
  const root = await scratch(), spool = new SpoolStore(root, 2, 64 * 1024 * 1024);
  const records = Array.from({ length: 50_000 }, (_, index) => trade(index % 2 ? "okx" : "binance", index));
  let turns = 0, running = true;
  const consumer = (async () => { while (running) { await yieldTurn(); turns++; } })();
  let batch;
  try { batch = await spool.finalize(records, "runtime:test", "producer:test", "runtime:test"); }
  finally { running = false; await consumer; }
  expect(turns).toBeGreaterThanOrEqual(48);
  const data = await readFile(batch.path), document = JSON.parse(data.toString());
  expect(document.records).toEqual(records);
  expect(data.toString()).toBe(canonicalJson(document) + "\n");
  expect(batch.sha256).toBe(sha256(data));
  await spool.verify(batch);
  const bounded = new SpoolStore(path.join(root, "bounded"), 2, data.length - 1);
  await expect(bounded.finalize(records, "runtime:test", "producer:test", "runtime:test")).rejects.toThrow("spool capacity exceeded");
  expect(await readdir(bounded.pendingRoot)).toEqual([]);
  await spool.acknowledge(batch);
  expect(await readdir(spool.pendingRoot)).toEqual([]);
}, 15_000);

it.each(["exit-zero", "early-deadline", "exit-three", "signal"])("reports %s durably before healthy peer completion and lands accepted facts", async fault => {
  const root = await scratch(), config = testConfig(root);
  config.required_lanes = ["binance|perp|BTCUSDT|TRADE", "okx|perp|BTCUSDT|TRADE"];
  config.specialized_workers = [];
  config.reconnect.terminal_failures = 1;
  await mkdir(config.paths.database_root, { recursive: true });
  let clock = Date.now(); const start = clock, end = start + 1000;
  vi.spyOn(Date, "now").mockImplementation(() => clock);
  vi.spyOn(console, "error").mockImplementation(() => {});
  const owner = new ProcessOwner("reliability"), stopAll = vi.spyOn(owner, "stopAllOwned");
  const landing = new LandingCoordinator(config, new PythonBridge(config, owner));
  const landed: string[] = [];
  vi.spyOn(landing, "land").mockImplementation(async batch => {
    const document = JSON.parse(await readFile(batch.path, "utf8"));
    landed.push(...document.records.map((row: any) => row.source_event_key));
    return { files: [], watermarks_by_lane: {}, rows_by_lane: {} } as any;
  });
  const supervisor = new Supervisor(config, landing, owner);
  let finishPeer!: () => void;
  vi.spyOn(supervisor as any, "spawnWorkstationWorker").mockImplementation((venue: unknown) => {
    const child = Object.assign(new EventEmitter(), { stdout: new PassThrough(), stderr: new PassThrough() });
    const finish = (healthy: boolean) => {
      clock = healthy ? end : start + 100;
      child.stdout.write(JSON.stringify({ type: "event", event: trade(healthy ? "okx" : "binance", 1) }) + "\n");
      if (healthy || fault === "early-deadline") child.stderr.write(JSON.stringify({ type: "session_report", report: {
        rejected_invalid_event: 0, session: { startedAt: new Date(start).toISOString(), finishedAt: new Date(clock).toISOString(),
          durationMs: clock - start, stopReason: "max_runtime_reached", venues: [{ connected: true, normalizationErrors: 0 }] }
      } }) + "\n");
      child.stdout.end(); child.stderr.end();
      child.emit("close", !healthy && fault === "signal" ? null : !healthy && fault === "exit-three" ? 3 : 0, !healthy && fault === "signal" ? "SIGTERM" : null);
    };
    if (venue === "binance") setImmediate(() => finish(false)); else finishPeer = () => finish(true);
    return { child, owned_pid: venue === "binance" ? 1 : 2 };
  });
  const lost = vi.fn(async worker => {
    expect(clock).toBeLessThan(end);
    expect(worker.coverage.result).toBe("FAIL");
    expect(landed).toEqual(["binance-BTCUSDT-1"]);
    const journal = (await readFile(path.join(config.paths.state_root, "producer-diagnostics/binance-perp.jsonl"), "utf8")).trim().split("\n").map(line => JSON.parse(line));
    expect(journal.some(row => row.event_type === "WORKER_COVERAGE_LOST" && row.premature && row.requested_deadline === end)).toBe(true);
    expect(journal.some(row => row.type === "WORKER_TERMINAL_FAILURE")).toBe(true);
    if (fault === "exit-three") expect(worker.terminal_failure.reason).toBe("BACKPRESSURE_ABORT");
    finishPeer();
  });
  const result = await supervisor.runBounded("reliable", 1000, 1000, { acknowledge_after_landing: true, on_worker_terminal_failure: lost });
  expect(lost).toHaveBeenCalledOnce();
  expect(result.state).toBe("DEGRADED");
  expect(result.workers.find(worker => worker.venue === "okx")?.terminal_state).toBe("COMPLETED");
  expect(landed).toEqual(["binance-BTCUSDT-1", "okx-BTCUSDT-1"]);
  expect(supervisor.pending.size).toBe(0);
  expect(stopAll).not.toHaveBeenCalled();
  const telemetry = JSON.parse(await readFile(path.join(config.paths.state_root, 'source-telemetry.json'), 'utf8'));
  expect(telemetry).toMatchObject({ state: 'STOPPED', queue_rows: 0, spool_rows: 0, write_failure: null });
  expect(telemetry.lanes.find((lane: any) => lane.venue === 'binance')).toMatchObject({ received: 1, persisted: 1, worker_state: 'FAILED' });
  expect(telemetry.lanes.find((lane: any) => lane.venue === 'okx')).toMatchObject({ received: 1, persisted: 1, worker_state: 'STOPPED' });
});

it("consumes two real child pipes across a 50k-row commit without lost or reordered Trades", async () => {
  const root = await scratch(), config = testConfig(root);
  config.required_lanes = ["binance|perp|BTCUSDT|TRADE", "okx|perp|BTCUSDT|TRADE"];
  config.specialized_workers = [];
  config.partition.max_rows = 50_000; config.partition.max_bytes = 32 * 1024 * 1024;
  config.queue.max_events = 100_000; config.queue.max_bytes = 64 * 1024 * 1024;
  await mkdir(config.paths.database_root, { recursive: true });
  vi.spyOn(console, "error").mockImplementation(() => {});
  const owner = new ProcessOwner("pipes"), landing = new LandingCoordinator(config, new PythonBridge(config, owner));
  const next: Record<string, number> = { binance: 0, okx: 0 }, batches: number[] = [];
  vi.spyOn(landing, "land").mockImplementation(async batch => {
    const document = JSON.parse(await readFile(batch.path, "utf8"));
    for (const row of document.records) expect(row.source_sequence).toBe(next[row.venue]!++);
    batches.push(document.records.length);
    return { files: [], watermarks_by_lane: {}, rows_by_lane: {} } as any;
  });
  const supervisor = new Supervisor(config, landing, owner);
  const outputModule = pathToFileURL(path.resolve("../workstation/apps/collector/src/bounded-json-output.ts")).href;
  vi.spyOn(supervisor as any, "spawnWorkstationWorker").mockImplementation((venue: any, _market: any, job: any, duration: any) => {
    // Fixed sleeps can overrun the synthetic producer on slow hosted runners.
    const source = `import { BoundedJsonOutput } from ${JSON.stringify(outputModule)};
      import { once } from 'node:events';
      import { setImmediate as yieldTurn, setTimeout as delay } from 'node:timers/promises';
      const start=Date.now(), output=new BoundedJsonOutput(process.stdout,()=>{process.exitCode=3});
      const row=${JSON.stringify(trade(venue, 0))};
      for(let i=0;i<26000;i++) {
        output.write({type:'event',event:{...row,source_sequence:i,source_event_key:row.venue+'-'+i}});
        if(i%256===0) { if(process.stdout.writableNeedDrain) await once(process.stdout,'drain'); await yieldTurn(); }
      }
      await output.flush(); await delay(Math.max(0,start+${duration}-Date.now()));
      const end=Date.now(); process.stderr.write(JSON.stringify({type:'session_report',output_pressure:output.pressure,report:{rejected_invalid_event:0,
        session:{startedAt:new Date(start).toISOString(),finishedAt:new Date(end).toISOString(),durationMs:end-start,stopReason:'max_runtime_reached',
          venues:[{connected:true,normalizationErrors:0}]}}})+'\\n');`;
    return owner.spawn(job, process.execPath, ["--import", "tsx", "--input-type=module", "-e", source], {
      cwd: process.cwd(), stdio: ["ignore", "pipe", "pipe"] });
  });
  try {
    const result = await supervisor.runBounded("pipes", 2000, 2000, { acknowledge_after_landing: true, retain_records: false });
    expect(result.state, await readFile(path.join(config.paths.state_root, "producer-diagnostics/binance-perp.jsonl"), "utf8")).toBe("HEALTHY");
    expect(result.events).toBe(52_000);
    expect(next).toEqual({ binance: 26_000, okx: 26_000 });
    expect(batches).toContain(50_000);
    expect(result.max_queue_depth).toBeLessThanOrEqual(config.queue.max_events);
    expect(supervisor.pending.size).toBe(0);
    expect(owner.ownedPids()).toEqual([]);
    for (const worker of result.workers) expect((worker.session_reports[0] as any).output_pressure.peak_queued_bytes).toBeLessThanOrEqual(8 * 1024 * 1024);
  } finally { owner.stopAllOwned(); }
}, 20_000);

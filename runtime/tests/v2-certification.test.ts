import { testL2Config } from "./helpers.js";
import { mkdtemp, readFile, rm, mkdir, writeFile } from "node:fs/promises";
import os from "node:os";
import path from "node:path";
import { expect, test, vi } from "vitest";
import { V2CertificationWorker, type SegmentJob } from "../src/v2-certification.js";
import { L2CaptureRun } from "../src/l2-capture.js";
import { semanticId } from "../src/identity.js";
import { ProcessOwner } from "../src/process-owner.js";
import { PythonBridge } from "../src/python-bridge.js";

test("actual certification child death leaves a failed durable job and no authority", async () => {
  const root = await mkdtemp(path.join(os.tmpdir(),"v2-child-death-"));
  const owner = new ProcessOwner("isolated-certifier-death"), spawn = owner.spawn.bind(owner);
  const injection = vi.spyOn(owner,"spawn").mockImplementation(job => {
    const child = spawn(job,process.execPath,["-e","process.stdout.write('{'); setInterval(()=>{},1000)"],{stdio:["ignore","pipe","pipe"]});
    setTimeout(() => child.child.kill("SIGKILL"),100);
    return child;
  });
  const worker = new V2CertificationWorker(root,new PythonBridge({paths:{python_path:process.execPath,backtest_root:root}},owner));
  try {
    await worker.submit({schema_version:"v2-segment-job-v1",root,identity:{start_ms:0,end_ms:3600000},previous_identity:null});
    await expect(worker.finish()).rejects.toThrow("failed");
    expect(worker.status).toMatchObject({pending_segments:1,failed_segments:1,completed_segments:0,state:"FAILED"});
    expect(owner.ownedPids()).toEqual([]);
  } finally { injection.mockRestore(); owner.stopAllOwned(); await rm(root,{recursive:true,force:true}); }
});

test("hour preparation drains its prefix and leaves future landing independent", async () => {
  const root = await mkdtemp(path.join(os.tmpdir(), "l2-prefix-test-"));
  const run = new L2CaptureRun(await testL2Config(root), "prefix-test");
  const internal = run as any;
  const order: string[] = [];
  let releaseObserver!: () => void;
  const observer = new Promise<void>(resolve => { releaseObserver = resolve; });
  internal.compactionTask = Promise.resolve().then(() => {
    internal.compactionTask = observer.finally(() => { internal.compactionTask = undefined; });
  });
  let release!: () => void;
  const held = new Promise<void>(resolve => { release = resolve; });
  const prepared = run.atMaintenanceBoundary(async () => { order.push("prepare"); await held; throw new Error("failed hour"); });
  const checked = expect(prepared).rejects.toThrow("failed hour");
  try {
    await new Promise<void>(resolve => setImmediate(resolve));
    expect(order).toEqual([]); // A just-finished compactor may start its boundary observer.
    releaseObserver();
    await vi.waitFor(() => expect(order).toEqual(["prepare"]));
    const nextLanding = internal.landingQueue.then(() => { order.push("land next"); });
    internal.enqueue(async () => { order.push("collect next"); });
    await internal.eventQueue;
    expect(order).toEqual(["prepare","land next","collect next"]);
    release(); await checked; await nextLanding;
    expect(order).toEqual(["prepare","land next","collect next"]);
  } finally { releaseObserver(); release(); await checked; }
});

test("restart merges orphaned freezes with queued hours before bounded ordered execution", async () => {
  const root = await mkdtemp(path.join(os.tmpdir(), "v2-recovery-order-"));
  const jobs = [0,1,2,3].map(hour => ({ schema_version: "v2-segment-job-v1" as const, root,
    identity: { start_ms: hour*3600000, end_ms: (hour+1)*3600000 }, previous_identity: null }));
  const order: number[] = [];
  const worker = new V2CertificationWorker(root, { runModule: async (_module, args) => {
    const job = JSON.parse(await readFile(args[2]!, "utf8"));
    order.push(job.identity.start_ms);
    return { verdict: "PASS", certificate_hash: "c".repeat(64) };
  } }, 2);
  try {
    await mkdir(path.join(root, "pending"));
    const id = semanticId("segment-job", jobs[1]!.identity).split(":")[1];
    await writeFile(path.join(root, "pending", `${id}.json`), JSON.stringify(jobs[1]));
    await worker.recover(jobs); await worker.finish();
    expect(order).toEqual([0,3600000,7200000,10800000]);
    expect(worker.status).toMatchObject({ completed_segments: 4, pending_segments: 0, state: "HEALTHY" });
    const measurement = JSON.parse(await readFile(path.join(root, "measurements", `${id}.json`), "utf8"));
    expect(measurement.identity).toEqual(jobs[1]!.identity);
    expect(measurement.certificate_hash).toBe("c".repeat(64));
    expect(measurement.completed_ms).toBeGreaterThanOrEqual(measurement.started_ms);
  } finally { await rm(root, { recursive: true, force: true }); }
});

test("hour closure and finalization serialize without poisoning acquisition maintenance", async () => {
  const root = await mkdtemp(path.join(os.tmpdir(), "l2-barrier-test-"));
  const run = new L2CaptureRun(await testL2Config(root), "barrier-test");
  const order: number[] = [];
  let release!: () => void;
  const wait = new Promise<void>(resolve => { release = resolve; });
  const first = run.atMaintenanceBoundary(async () => { order.push(1); await wait; order.push(2); throw new Error("invalid hour"); });
  const checked = expect(first).rejects.toThrow("invalid hour");
  const second = run.atMaintenanceBoundary(async () => { order.push(3); });
  await Promise.resolve(); expect(order).toEqual([]);
  release(); await checked; await second;
  expect(order).toEqual([1,2,3]);
});

test("serialized bounded children leave durable pending work on failure", async () => {
  const root = await mkdtemp(path.join(os.tmpdir(), "v2-worker-"));
  let release!: () => void;
  const gate = new Promise<void>(resolve => { release = resolve; });
  let calls = 0;
  const worker = new V2CertificationWorker(root, { runModule: async () => { calls++; await gate; return { verdict: "PASS", certificate_hash: "a".repeat(64) }; } }, 2);
  const job = (hour: number): SegmentJob => ({ schema_version: "v2-segment-job-v1", root,
    identity: { start_ms: hour*3600000, end_ms: (hour+1)*3600000 }, previous_identity: null });
  try {
    await Promise.all([worker.submit(job(0)), worker.submit(job(0))]);
    await worker.submit(job(1));
    expect(calls).toBe(1);
    await expect(worker.submit(job(2))).rejects.toThrow("BACKLOG_LIMIT");
    release();
    await expect(worker.finish()).rejects.toThrow("BACKLOG_LIMIT");
    const status = JSON.parse(await readFile(path.join(root, "status.json"), "utf8"));
    expect(status.state).toBe("FAILED");
    expect(status.maximum_validation_lag_ms).toBeGreaterThan(0);
    const restarted = new V2CertificationWorker(root, { runModule: async () => ({ state: "COMPLETED", verdict: "PASS", certificate_hash: "a".repeat(64) }) });
    await restarted.recover();
    await expect(restarted.finish()).rejects.toThrow("BACKLOG_LIMIT");
  } finally { release(); await rm(root, { recursive: true, force: true }); }
});

test("failed certification preserves its restart job", async () => {
  const root = await mkdtemp(path.join(os.tmpdir(), "v2-fail-"));
  const worker = new V2CertificationWorker(root, { runModule: async () => { throw new Error("SOURCE_GAP"); } });
  try {
    await worker.submit({ schema_version: "v2-segment-job-v1", root, identity: { start_ms: 0, end_ms: 3600000 }, previous_identity: null });
    await expect(worker.finish()).rejects.toThrow("SOURCE_GAP");
    expect(worker.status.pending_segments).toBe(1);
  } finally { await rm(root, { recursive: true, force: true }); }
});

test("a failed hour retains debt without implicit retry while the next job runs", async () => {
  const root = await mkdtemp(path.join(os.tmpdir(), "v2-next-"));
  let calls = 0;
  const worker = new V2CertificationWorker(root, { runModule: async () => {
    if (++calls === 1) throw new Error("WORKER_DIED");
    return { verdict: "PASS", certificate_hash: "b".repeat(64) };
  } });
  try {
    for (const hour of [0,1]) await worker.submit({ schema_version: "v2-segment-job-v1", root,
      identity: { start_ms: hour*3600000, end_ms: (hour+1)*3600000 }, previous_identity: null });
    await expect(worker.finish()).rejects.toThrow("WORKER_DIED");
    expect(worker.status).toMatchObject({ completed_segments: 1, pending_segments: 1, failed_segments: 1, state: "FAILED" });
    const inspect = vi.fn(async () => ({ state: "COMPLETED", verdict: "PASS", certificate_hash: "b".repeat(64) }));
    const restarted = new V2CertificationWorker(root, { runModule: inspect });
    await restarted.recover(); await expect(restarted.finish()).rejects.toThrow("WORKER_DIED");
    expect(restarted.status).toMatchObject({ completed_segments: 1, pending_segments: 1, durable_failed: 1, runnable_ready: 0, runnable_active: 0, state: "FAILED" });
    expect(inspect).toHaveBeenCalledTimes(1); // Only verify the completed identity.
    // The failed identity is never retried simply because this process restarted.
    await expect((await import("node:fs/promises")).readdir(path.join(root, "failures"))).resolves.toHaveLength(1);
  } finally { await rm(root, { recursive: true, force: true }); }
});

test("16 missing predecessor chains exceed 32 durable debts without consuming healthy capacity, including restart", async () => {
  const root = await mkdtemp(path.join(os.tmpdir(), "v2-debt-cascade-"));
  const runModule = vi.fn(async (_module: string, args: string[]) => ({ state: args[0] === "inspect" ? "COMPLETED" : "READY", verdict: "PASS", certificate_hash: "c".repeat(64) }));
  const worker = new V2CertificationWorker(root, { runModule });
  const identity = (hour: number, product: number) => ({ start_ms: hour * 3600000, end_ms: (hour + 1) * 3600000, product: `product-${product}`, source: "fixture" });
  try {
    for (let hour = 1; hour <= 4; hour++) {
      for (let product = 0; product < 16; product++) await worker.submit({ schema_version: "v2-segment-job-v1", root,
        identity: identity(hour, product), previous_identity: identity(hour - 1, product) });
      await worker.submit({ schema_version: "v2-segment-job-v1", root, identity: identity(hour, 99), previous_identity: null });
      await expect(worker.finish()).rejects.toThrow("BLOCKED_PREDECESSOR");
      expect(worker.status).toMatchObject({ blocked_predecessor: hour * 16, total_unresolved_debt: hour * 16,
        runnable_ready: 0, runnable_active: 0, completed: hour, active_workers: 0, worker_state: "IDLE" });
    }
    expect(runModule).toHaveBeenCalledTimes(4);
    const restarted = new V2CertificationWorker(root, { runModule });
    await restarted.recover(); await expect(restarted.finish()).rejects.toThrow("BLOCKED_PREDECESSOR");
    expect(runModule).toHaveBeenCalledTimes(8); // Four proof inspections, no blocked child calls.
    expect(restarted.status).toMatchObject({ blocked_predecessor: 64, completed: 4, total_unresolved_debt: 64, runnable_ready: 0, runnable_active: 0, active_workers: 0 });
    const durable = JSON.parse(await readFile(path.join(root, "status.json"), "utf8"));
    expect(durable).toMatchObject({ worker_state: "IDLE", as_of: expect.any(String), last_progress_utc: expect.any(String), age_basis: "ELAPSED_SINCE_SEGMENT_END" });
    const id = semanticId("segment-job", identity(1, 0)).split(":")[1];
    const entry = JSON.parse(await readFile(path.join(root, "states", `${id}.json`), "utf8"));
    expect(entry.reason).toMatchObject({ predecessor: identity(0, 0), predecessor_state: "UNAVAILABLE", source: "fixture", product: "product-0" });
    await expect(readFile(path.join(root, "certification", id!, "certificate.json"))).rejects.toMatchObject({ code: "ENOENT" });
  } finally { await rm(root, { recursive: true, force: true }); }
});

test("corrupt derived certification state fails closed at recovery", async () => {
  const root = await mkdtemp(path.join(os.tmpdir(), "v2-debt-corrupt-"));
  try {
    const worker = new V2CertificationWorker(root, { runModule: async () => { throw new Error("SOURCE_GAP"); } });
    const job: SegmentJob = { schema_version: "v2-segment-job-v1", root, identity: { start_ms: 0, end_ms: 3600000 }, previous_identity: null };
    await worker.submit(job); await expect(worker.finish()).rejects.toThrow("SOURCE_GAP");
    const id = semanticId("segment-job", job.identity).split(":")[1];
    const file = path.join(root, "states", `${id}.json`), state = JSON.parse(await readFile(file, "utf8"));
    state.state = "COMPLETED"; await writeFile(file, JSON.stringify(state));
    const child = vi.fn();
    await expect(new V2CertificationWorker(root, { runModule: child }).recover()).rejects.toThrow("corrupt certification state");
    expect(child).not.toHaveBeenCalled();
  } finally { await rm(root, { recursive: true, force: true }); }
});

test("explicit prepared-debt recovery retains sticky failure even without a status file", async () => {
  const root = await mkdtemp(path.join(os.tmpdir(), "v2-prepared-recovery-"));
  const job: SegmentJob = { schema_version: "v2-segment-job-v1", root, identity: { start_ms: 0, end_ms: 3600000 }, previous_identity: null };
  const runModule = vi.fn(async (_module: string, args: string[]) => ({ state: args[0] === "inspect" ? "COMPLETED" : "READY", verdict: "PASS", certificate_hash: "c".repeat(64) }));
  try {
    const worker = new V2CertificationWorker(root, { runModule });
    await worker.recordUncertified(job, "V2_PREPARATION_DEFERRED_BY_DEADLINE");
    await expect(worker.finish()).rejects.toThrow("DEFERRED_BY_DEADLINE");
    expect(runModule).not.toHaveBeenCalled();
    await worker.resumePrepared(job);
    await expect(worker.finish()).rejects.toThrow("DEFERRED_BY_DEADLINE");
    expect(worker.status).toMatchObject({ completed: 1, total_unresolved_debt: 0, state: "FAILED", worker_state: "IDLE" });
    await rm(path.join(root, "status.json"));
    const restarted = new V2CertificationWorker(root, { runModule });
    await restarted.recover();
    await expect(restarted.finish()).rejects.toThrow("DEFERRED_BY_DEADLINE");
    const changed = new V2CertificationWorker(root, { runModule: async () => ({ state: "COMPLETED", certificate_hash: "d".repeat(64) }) });
    await expect(changed.recover()).rejects.toThrow("proof changed");
  } finally { await rm(root, { recursive: true, force: true }); }
});

test("predecessor release and new admission cannot both claim the final runnable slot", async () => {
  const root = await mkdtemp(path.join(os.tmpdir(), "v2-admission-race-"));
  const identity = (hour: number) => ({ start_ms: hour*3600000, end_ms: (hour+1)*3600000 });
  const job = (hour: number, previous: number | null): SegmentJob => ({ schema_version: "v2-segment-job-v1", root,
    identity: identity(hour), previous_identity: previous === null ? null : identity(previous) });
  let release!: () => void, certRelease!: () => void;
  const gate = new Promise<void>(resolve => { release = resolve; });
  const certGate = new Promise<void>(resolve => { certRelease = resolve; });
  const invoke = vi.fn(async (_module: string, args: string[]) => {
    if (args[0] === "eligibility") { await gate; return { state: "READY" }; }
    await certGate; return { verdict: "PASS", certificate_hash: "c".repeat(64) };
  });
  const worker = new V2CertificationWorker(root, { runModule: invoke }, 1);
  try {
    await worker.submit(job(1, 0));
    const pred = semanticId("segment-job", identity(0)).split(":")[1]!;
    await mkdir(path.join(root, "certification", pred), { recursive: true });
    await writeFile(path.join(root, "certification", pred, "certificate.json"), "{}");
    const refreshed = (worker as any).refreshBlocked(true) as Promise<void>;
    await vi.waitFor(() => expect(invoke).toHaveBeenCalledTimes(1));
    const admitted = worker.submit(job(5, null)).catch(error => String(error));
    await new Promise<void>(resolve => setImmediate(resolve));
    expect(worker.status.runnable_ready + worker.status.runnable_active).toBe(0);
    release(); await refreshed;
    expect(await admitted).toContain("BACKLOG_LIMIT");
    (worker as any).start(); certRelease();
    await expect(worker.finish()).rejects.toThrow();
    expect(worker.status).toMatchObject({ completed: 1, terminal_uncertified: 1, runnable_active: 0, runnable_ready: 0 });
  } finally { release(); certRelease(); await worker.finish().catch(() => {}); await rm(root, { recursive: true, force: true }); }
});

test("v2 predecessor epoch admission keeps earlier failed debt and certifies the recovered hour", async () => {
  const root = await mkdtemp(path.join(os.tmpdir(), "v2-epoch-"));
  const runModule = vi.fn(async (_module: string, args: string[]) => args[0] === "eligibility"
    ? { state: "READY", predecessor_epoch: 3600000 }
    : { verdict: "PASS", certificate_hash: "e".repeat(64) });
  const worker = new V2CertificationWorker(root, { runModule });
  const first: SegmentJob = { schema_version: "v2-segment-job-v1", root, identity: { start_ms: 0, end_ms: 3600000 }, previous_identity: null };
  try {
    await worker.recordUncertified(first, "DISCONNECT");
    await worker.submit({ ...first, identity: { start_ms: 3600000, end_ms: 7200000 }, previous_identity: first.identity, allow_new_epoch: true });
    await expect(worker.finish()).rejects.toThrow("DISCONNECT");
    expect(worker.status).toMatchObject({ terminal_uncertified: 1, completed: 1, blocked_predecessor: 0 });
    expect(runModule.mock.calls.filter(call => call[1][0] === "certify")).toHaveLength(1);
    expect(runModule.mock.calls[0]![1][0]).toBe("eligibility");
  } finally { await rm(root, { recursive: true, force: true }); }
});

test("continuous recent inventory stays bounded while old failed evidence and debt remain",async()=>{
 const root=await mkdtemp(path.join(os.tmpdir(),"v2-continuous-inventory-"));
 const worker=new V2CertificationWorker(root,{runModule:vi.fn()} as any,32,600000,true);
 const first:SegmentJob={schema_version:"v2-segment-job-v1",root,identity:{run_id:"continuous",start_ms:0,end_ms:3600000},previous_identity:null};
 const id=semanticId("segment-job",first.identity).split(":")[1]!;
 try {
  await worker.recordUncertified(first,"retained historical failure");
  const file=path.join(root,"states",`${id}.json`),before=await readFile(file,"utf8");
  worker.archiveCompletedBefore(7200000);
  expect(worker.status).toMatchObject({terminal_uncertified:1,total_unresolved_debt:1});
  const second={...first,identity:{...first.identity,start_ms:7200000,end_ms:10800000}};
  await worker.recordUncertified(second,"later evidence");
  const recent=JSON.parse(await readFile(path.join(root,"recent-states.json"),"utf8"));
  expect(recent.entries).toHaveLength(1);expect(recent.entries[0].job.identity).toEqual(second.identity);
  expect(await readFile(file,"utf8")).toBe(before);
  expect(worker.status).toMatchObject({terminal_uncertified:2,total_unresolved_debt:2});
 } finally {await rm(root,{recursive:true,force:true});}
});

test("partial startup is retained without debt, failure or certificate across recovery and archival", async () => {
  const root=await mkdtemp(path.join(os.tmpdir(),"partial-start-"));
  const bridge={runModule:vi.fn(async()=>({state:"READY"}))};
  const job:SegmentJob={schema_version:"v2-segment-job-v1",root,identity:{start_ms:0,end_ms:3600000},previous_identity:null};
  try {
    const w=new V2CertificationWorker(root,bridge,32,600000,true,100);
    await w.recordPartialStart(job);await w.finish();
    expect(w.status).toMatchObject({partial_start:1,total_unresolved_debt:0,failure:null,completed:0});
    const restored=new V2CertificationWorker(root,bridge,32,600000,true,100);await restored.recover();await restored.finish();
    restored.archiveCompletedBefore(7200000);
    expect(restored.status).toMatchObject({partial_start:1,total_unresolved_debt:0,oldest_unresolved_debt_age_ms:0,failure:null});
    expect(bridge.runModule).not.toHaveBeenCalled();
    await expect(w.recordPartialStart({...job,identity:{start_ms:3600000,end_ms:7200000}})).rejects.toThrow("invalid startup");
    await w.recordUncertified(job,"ACTUAL_FAULT");expect(w.status.failure).toBe("ACTUAL_FAULT");
  } finally {await rm(root,{recursive:true,force:true});}
});

test.each([true,false])("full hour after partial startup still requires native epoch eligibility (%s)", async eligible => {
  const root=await mkdtemp(path.join(os.tmpdir(),"partial-epoch-"));
  const bridge={runModule:vi.fn(async(_module:string,args:string[])=>args[0]==="eligibility"
    ? {state:eligible?"READY":"BLOCKED_PREDECESSOR"} : {verdict:"PASS",certificate_hash:"c".repeat(64)})};
  const first:SegmentJob={schema_version:"v2-segment-job-v1",root,identity:{start_ms:0,end_ms:3600000},previous_identity:null};
  try {
    const w=new V2CertificationWorker(root,bridge,32,600000,true,100);await w.recordPartialStart(first);
    await w.submit({...first,identity:{start_ms:3600000,end_ms:7200000},previous_identity:first.identity,allow_new_epoch:true});
    if(eligible) {await w.finish();expect(w.status).toMatchObject({completed:1,partial_start:1,failure:null,total_unresolved_debt:0});}
    else {await expect(w.finish()).rejects.toThrow();expect(w.status.blocked_predecessor).toBe(1);}
    expect(bridge.runModule).toHaveBeenCalled();
  } finally {await rm(root,{recursive:true,force:true});}
});

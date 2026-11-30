import { mkdtemp, readFile, rm } from "node:fs/promises";
import os from "node:os";
import path from "node:path";
import { setTimeout as delay } from "node:timers/promises";
import { execFile } from "node:child_process";
import { promisify } from "node:util";
import { expect, test, vi } from "vitest";
import { V2FrontierWorker } from "../src/v2-frontier-worker.js";
import { ProcessOwner } from "../src/process-owner.js";
import { PythonBridge } from "../src/python-bridge.js";
import { testConfig } from "./helpers.js";
import { withPreparationOwner } from "../src/v2-preparation.js";

async function rig() {
  const root=await mkdtemp(path.join(os.tmpdir(),"frontier-worker-"));
  const owner=new ProcessOwner("frontier-worker-test"), bridge=new PythonBridge(testConfig(root),owner);
  return {root,owner,bridge};
}

test("post-commit enqueue is synchronous, bounded and does no worker I/O", async () => {
  const r=await rig(), spawn=vi.spyOn(r.owner,"spawn"), worker=new V2FrontierWorker(r.bridge,r.root,2);
  try {
    worker.pause();
    expect(worker.enqueue({path:"a",role:"data"})).toBe(true);
    expect(worker.enqueue({path:"a",role:"data"})).toBe(true);
    expect(worker.enqueue({path:"b",role:"data"})).toBe(true);
    expect(worker.enqueue({path:"c",role:"data"})).toBe(false);
    expect(spawn).not.toHaveBeenCalled();
    expect(worker.metrics).toMatchObject({queue_depth:2,queue_limit:2,dropped_count:1,rebuild_state:"REQUIRED"});
  } finally { await worker.stop();r.owner.stopAllOwned();await rm(r.root,{recursive:true,force:true}); }
});

test("worker failure preserves committed facts and reports bounded durable lag", async () => {
  const r=await rig();
  vi.spyOn(r.owner,"spawn").mockImplementation(() => { throw Error("injected spawn failure"); });
  const worker=new V2FrontierWorker(r.bridge,r.root);
  try {
    expect(worker.enqueue({path:"committed.json",role:"data"})).toBe(true);
    await vi.waitFor(() => expect(worker.metrics.state).toBe("FAILED"));
    expect(worker.enqueue({path:"later.json",role:"data"})).toBe(false);
    await worker.stop();
    const status=JSON.parse(await readFile(path.join(r.root,"frontier-index/status.json"),"utf8"));
    expect(status).toMatchObject({state:"FAILED",failed_count:1,queue_depth:1,rebuild_state:"REQUIRED"});
    expect(status.oldest_pending_age_ms).toBeGreaterThanOrEqual(0);
  } finally { await worker.stop();r.owner.stopAllOwned();await rm(r.root,{recursive:true,force:true}); }
});

test("actual post-commit worker restarts from durable progress and seal repairs lost hints", async () => {
  const r=await rig();let worker=new V2FrontierWorker(r.bridge,r.root);
  const repo=path.dirname(r.bridge.config.paths.backtest_root);
  const python=async (code:string) => promisify(execFile)(r.bridge.config.paths.python_path,["-B","-c",code,r.root],{cwd:repo,windowsHide:true,env:{...process.env,PYTHONPATH:repo,PYTHONDONTWRITEBYTECODE:"1"}});
  try {
    await python("import sys;from pathlib import Path;from backtest.tests.support.v2_preparation import fixture;fixture(Path(sys.argv[1]))");
    worker.enqueue({path:"l2-receipts/0.json",role:"coverage"});
    await vi.waitFor(() => expect(worker.metrics.processed_count).toBe(1),{timeout:15000});
    await worker.stop();
    worker=new V2FrontierWorker(r.bridge,r.root);
    worker.enqueue({path:"l2-receipts/0.json",role:"coverage"});
    await vi.waitFor(() => expect(worker.metrics.processed_count).toBe(1),{timeout:15000});
    worker.pause();
    // A failed/dropped queue hint is repaired from the immutable closed plan.
    const result=await withPreparationOwner(r.bridge,r.root,owner => r.bridge.runModule("backtest.discovery.data.v2_preparation",["turn","--root",r.root,"--input",path.join(r.root,"hours/0/plan.json"),"--owner",owner],"frontier-test",120000));
    expect(result.state).toBe("COMPACTION");
    worker.verified(String(result.frontier_hash));
    await delay(5);await worker.stop();
    const status=JSON.parse(await readFile(path.join(r.root,"frontier-index/status.json"),"utf8"));
    expect(status).toMatchObject({state:"STOPPED",rebuild_state:"VERIFIED",last_verified_generation:result.frontier_hash});
  } finally {await worker.stop();r.owner.stopAllOwned();await rm(r.root,{recursive:true,force:true});}
},40000);

// Offline only: the Python observer creates and verifies this disposable fixture.
import { appendFileSync, readFileSync, writeFileSync } from "node:fs";
import path from "node:path";
import { IndependentCompactionRunner } from "../src/l2-compaction-runner.js";
import { PythonBridge } from "../src/python-bridge.js";
import { ProcessOwner } from "../src/process-owner.js";

const [root, python, fault = "none", evidence = root, runId] = process.argv.slice(2);
if (!root || !python || !evidence || !["none", "timeout", "nonzero", "corrupt", "job-close", "owner-wait"].includes(fault)) throw new Error("invalid offline reproducer arguments");
const fixture = JSON.parse(readFileSync(path.join(root, "fixture.json"), "utf8"));
if (fixture.disposable !== true || path.resolve(fixture.root) !== path.resolve(root)) throw new Error("requires a disposable fixture");
const owner = new ProcessOwner("offline-finalizer-repro");
const spawn = owner.spawn.bind(owner);
// Keep an actual Python child alive long enough to stop the owning Scheduler task.
if (fault === "owner-wait") {
  owner.spawn = (job) => spawn(job, python, ["-c", "import time; time.sleep(60)"], { stdio: ["ignore", "pipe", "pipe"] });
}
if (fault === "timeout" || fault === "nonzero") {
  owner.spawn = (job) => spawn(job, process.execPath, ["-e", fault === "timeout"
    ? "setInterval(() => {}, 1000)" : "process.stderr.write('injected finalizer exit'); process.exit(23)"], { stdio: ["ignore", "pipe", "pipe"] });
}
const runner = new IndependentCompactionRunner(new PythonBridge({ paths: {
  python_path: python, backtest_root: path.resolve(import.meta.dirname, "../../backtest")
} }, owner), path.join(root, "parquet"), fault === "timeout" ? 500 : 30_000, 60_000);
const state = () => ({ at: new Date().toISOString(), driver_pid: process.pid, parent_pid: process.ppid,
  stage: runner.pid ? "FINALIZER_CHILD_RUNNING" : "FINALIZING", child_pid: runner.pid ?? null, child: runner.last ?? null });
const beat = () => writeFileSync(path.join(evidence, "heartbeat.json"), JSON.stringify(state()));
const timer = setInterval(beat, 100);
let result: Record<string, unknown>;
try {
  const task = runner.finalize(undefined, undefined, 4, async (child) => {
    appendFileSync(path.join(evidence, "finalizer-invocations.jsonl"), JSON.stringify({ ...state(), result: child }) + "\n");
  });
  beat();
  const output = await task;
  if (!output.maintenance_quiescent) throw new Error("finalizer did not reach quiescence");
  result = { ...state(), result: "PASS", output };
} catch (error) {
  result = { ...state(), result: "FAIL", error: String(error) };
  process.exitCode = 1;
} finally {
  clearInterval(timer);
  await runner.stop();
}
result.run_id = runId;
writeFileSync(path.join(evidence, "driver-terminal.json"), JSON.stringify(result));
process.stdout.write(JSON.stringify(result) + "\n");

// Offline only: the original capture authority is never promoted or rewritten.
import { mkdir, readFile } from "node:fs/promises";
import { appendFileSync, writeFileSync } from "node:fs";
import { execFileSync } from "node:child_process";
import { createHash } from "node:crypto";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { L2CaptureRun } from "../src/l2-capture.js";
import { admitL2Paths } from "../src/path-admission.js";
import { finalizeMicrostructureCapture } from "../src/microstructure-capture.js";
import { atomicWriteJson } from "../src/fs-safe.js";
import { ProcessOwner } from "../src/process-owner.js";
import { PythonBridge } from "../src/python-bridge.js";
import { LandingCoordinator } from "../src/landing.js";
import { Supervisor } from "../src/supervisor.js";

const [dataArg, outputArg] = process.argv.slice(2);
if (!dataArg || !outputArg) throw new Error("isolated data root and new output root required");
const data = path.resolve(dataArg), root = path.resolve(outputArg);
const copy = JSON.parse(await readFile(path.join(data, "isolated-copy.json"), "utf8"));
if (!copy.disposable || path.resolve(copy.root) !== data || copy.capture_duration_ms !== 86_400_000
  || root === data || root.startsWith(data + path.sep) || data.startsWith(root + path.sep)) throw new Error("invalid isolated full-scale copy");
const native = JSON.parse(await readFile(path.join(data, "last-telemetry.json"), "utf8"));
if (native.l2.capture_state !== "CAPTURE_COMPLETE" || native.l2.pending_batches !== 0 || native.l2.spool_rows !== 0
  || native.trades.capture_state !== "COMPLETED" || native.trades.pending_batches !== 0 || native.trades.spool_rows !== 0) throw new Error("capture was not settled");
const contract = JSON.parse(await readFile(path.join(data, "run-contract.json"), "utf8"));
const repository = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "../..");
const git = (...args: string[]) => execFileSync("git", ["-c", `safe.directory=${repository.replaceAll("\\", "/")}`, ...args], { cwd: repository, encoding: "utf8", windowsHide: true }).trim();
const files = [...new Set([...git("ls-files").split(/\r?\n/), ...git("ls-files", "--others", "--exclude-standard").split(/\r?\n/)])]
  .filter(file => /^(runtime\/(src|config|scripts)|workstation\/(apps|packages)|backtest\/discovery\/data)\//.test(file) && /\.(ts|py|json)$/.test(file)).sort();
const hashes = async () => Object.fromEntries(await Promise.all(files.map(async file => [file, createHash("sha256").update(await readFile(path.join(repository, file))).digest("hex")])));
const commit = git("rev-parse", "HEAD"), sourceBefore = await hashes();
const paths = { ...contract.l2.paths, state_root: root, dataset_root: data,
  backtest_root: path.join(repository, "backtest"), workstation_root: path.join(repository, "workstation") };
admitL2Paths({ ...contract.l2, paths }, "l2");
await mkdir(path.join(root, "l2"), { recursive: true });
await atomicWriteJson(path.join(root, "reproducer-scope.json"), { factual_authority: false, data_copy: data, original_run_id: contract.run_id });
await atomicWriteJson(path.join(root, "source-before.json"), sourceBefore);
await atomicWriteJson(path.join(root, "driver-pid.json"), { pid: process.pid, parent_pid: process.ppid, started_at: Date.now() });
const l2 = new L2CaptureRun({ ...contract.l2, paths }, "l2");
// Inspect the existing settled-state finalizer, without calling run() or any worker.
// ponytail: diagnostic access to private methods; promote a resume API only if production needs one.
const settled = l2 as any;
settled.maintenanceStopping = true;
let stage = "FORCED_L2_FINALIZATION";
const beat = () => writeFileSync(path.join(root, "heartbeat.json"), JSON.stringify({ at: new Date().toISOString(),
  driver_pid: process.pid, parent_pid: process.ppid, child_pid: settled.compactionRunner.pid ?? null, stage }));
const enterStage = (value: string) => {
  stage = value;
  appendFileSync(path.join(root, "stages.jsonl"), JSON.stringify({ stage, at: new Date().toISOString(), pid: process.pid }) + "\n");
  beat();
};
enterStage(stage);
const timer = setInterval(beat, 250);
const tradeConfig = { ...contract.trades, paths: { ...contract.trades.paths, ...paths, state_root: path.join(data, "trades") } };
const owner = new ProcessOwner("offline-finalization");
const bridge = new PythonBridge(tradeConfig, owner);
const landing = new LandingCoordinator(tradeConfig, bridge, path.join(data, "trades", "parquet"));
const supervisor = new Supervisor(tradeConfig, landing, owner);
try {
  await settled.finalizeCompaction();
  enterStage("L2_QUIESCENCE_AND_WRITER_SETTLEMENT");
  await settled.compactionRunner.stop();
  await settled.compactionTask;
  await settled.writer.shutdown();
  const report = await finalizeMicrostructureCapture({ root, runId: "offline-lifetime", durationMs: 86_400_000,
    started: Date.parse(contract.start), commit, sourceBefore, hashes, git,
    // Last telemetry is not a recovered terminal capture report. Preserve missing evidence as FAIL.
    l2Report: { ...native.l2, result: "FAILED", capture_result: "FAIL", maintenance_result: settled.maintenanceResult,
      compaction: settled.compaction, error: settled.maintenanceError ?? "original terminal capture report unavailable" },
    tradeReport: { state: "FAILED", workers: [], error: "original terminal worker reports unavailable" },
    trades: tradeConfig, lanes: new Map(Object.entries(native.trades.lanes)), tradeLifecycle: {
      capture_state: native.trades.capture_state, capture_result: native.trades.capture_result,
      capture_error: native.trades.capture_error, capture_failed_at: native.trades.capture_failed_at, terminal_reason: native.trades.terminal_reason },
    telemetryFailure: "offline lifetime replay, not capture certification", supervisor, bridge, landing,
    stage: enterStage });
  enterStage("TERMINAL_EXIT");
  const exit = { result: "FAIL", lifetime_path_completed: true, finalizer_result: settled.maintenanceResult,
    normal_finalization_result: settled.maintenanceResult === "PASS" && report.trade_audit_result === "PASS"
      && !report.source_changed_during_soak && report.finalization_errors.length === 0 ? "PASS" : "FAIL",
    trade_audit_result: report.trade_audit_result, source_after_result: report.source_changed_during_soak ? "FAIL" : "PASS",
    driver_pid: process.pid, parent_pid: process.ppid, exit_code: 1, at: new Date().toISOString(),
    scope: "real production finalization on copied full 24H stores; missing original terminal capture evidence remains FAIL" };
  await atomicWriteJson(path.join(root, "driver-terminal.json"), exit);
  process.stdout.write(JSON.stringify(exit) + "\n");
  process.exitCode = 1;
} catch (error) {
  const failure = { schema_version: "microstructure-terminal-failure-v1", run_id: "offline-lifetime", result: "FAIL",
    readiness_result: "FAIL", stage, pid: process.pid, parent_pid: process.ppid, at: new Date().toISOString(), error: String(error) };
  try { await atomicWriteJson(path.join(root, "terminal-failure.json"), failure); }
  catch (publicationError) { process.stderr.write(JSON.stringify({ ...failure, evidence_error: String(publicationError) }) + "\n"); }
  process.exitCode = 1;
} finally {
  clearInterval(timer);
  await settled.compactionRunner.stop();
  owner.stopAllOwned();
}

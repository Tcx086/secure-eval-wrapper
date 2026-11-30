import { createHash } from "node:crypto";
import { access, mkdir, readdir, readFile, writeFile } from "node:fs/promises";
import path from "node:path";
import { atomicWriteJson, readJson } from "../src/fs-safe.js";
import { loadConfig, type RuntimeConfig } from "../src/config.js";
import { LandingCoordinator } from "../src/landing.js";
import { ProcessOwner } from "../src/process-owner.js";
import { PythonBridge } from "../src/python-bridge.js";
import { RecoveryManager } from "../src/recovery.js";
import { SpoolStore } from "../src/spool.js";
import type { NormalizedPublicTrade, PublicMarketType, Venue } from "../src/types.js";

const LANES = (["binance", "okx", "bybit"] as Venue[])
  .flatMap((venue) => ["BTCUSDT", "ETHUSDT"].map((symbol) => ({ venue, market: "perp" as PublicMarketType, symbol })));
const args = new Map(process.argv.slice(2).map((value, index, values) => [value, values[index + 1]]));
if (!args.has("--work-root")) throw new Error("--work-root is required");
const workRoot = path.resolve(args.get("--work-root")!);
const rows = Number(args.get("--rows") ?? "50000");
if (!Number.isSafeInteger(rows) || rows !== 50_000) throw new Error("preflight requires exactly 50000 rows");
const pythonPath = args.get("--python-path");
if (args.has("--python-path") && (!pythonPath || !path.isAbsolute(pythonPath))) throw new Error("--python-path must be an absolute executable path");
await mkdir(workRoot, { recursive: true });
const capture = await loadConfig(path.resolve("config", "research-first-capture-v2.json"));
const records = Array.from({ length: rows }, (_, index) => event(index));

if (args.has("--outer-worker")) await runOuterWorker();
else process.stdout.write(`${JSON.stringify(await runCrashPreflight())}\n`);

async function runCrashPreflight() {
  const normal = await normalCapture(path.join(workRoot, "normal"));
  const crash1 = await crashBeforeSpoolDurable(path.join(workRoot, "crash-1"));
  const crash2 = await crashAfterSpoolBeforeParquet(path.join(workRoot, "crash-2"));
  const crash3 = await crashMidParquet(path.join(workRoot, "crash-3"));
  const crash4 = await crashAfterParquetBeforeAck(path.join(workRoot, "crash-4"));
  return {
    schema_version: "collector-reset-crash-preflight-v1",
    rows,
    lanes: LANES.length,
    normal,
    crash_1_before_spool_durable: crash1,
    crash_2_spool_durable_before_parquet: crash2,
    crash_3_mid_parquet: crash3,
    crash_4_parquet_durable_before_ack: crash4,
    durable_spooled_rows_lost: crash2.rows_lost + crash3.rows_lost + crash4.rows_lost,
    result: [normal, crash1, crash2, crash3, crash4].every((value) => value.result === "PASS") ? "PASS" : "FAIL"
  };
}

async function normalCapture(root: string) {
  const runtime = runtimeAt(root, "normal");
  try {
    const spoolStarted = performance.now();
    const batch = await runtime.spool.finalize(records, "preflight:normal", "workstation:preflight", "runtime:preflight");
    await runtime.spool.verify(batch);
    const spoolDurable = performance.now();
    const output = await runtime.landing.land(batch, "preflight-normal");
    const parquetDurable = performance.now();
    await runtime.landing.verify(output.files, "preflight-normal-readback");
    const readbackComplete = performance.now();
    await runtime.spool.acknowledge(batch);
    const ackComplete = performance.now();
    const landedRows = output.files.reduce((sum, file) => sum + file.row_count, 0);
    const landingMs = parquetDurable - spoolDurable;
    const pass = output.rows_written === rows && landedRows === rows && await pendingDepth(runtime) === 0;
    return {
      result: pass ? "PASS" : "FAIL",
      rows_input: rows,
      rows_recoverable: landedRows,
      pending_spool_after: await pendingDepth(runtime),
      causal_violations: causalViolations(records),
      spool_persist_latency_ms: rounded(spoolDurable - spoolStarted),
      parquet_landing_latency_ms: rounded(landingMs),
      readback_verification_latency_ms: rounded(readbackComplete - parquetDurable),
      ack_latency_ms: rounded(ackComplete - readbackComplete),
      rows_per_second: rounded(rows * 1000 / landingMs),
      parquet_files: output.files.length
    };
  } finally {
    runtime.owner.stopAllOwned();
  }
}

async function crashBeforeSpoolDurable(root: string) {
  const runtime = runtimeAt(root, "crash-1");
  try {
    await runtime.spool.initialize();
    const partial = path.join(runtime.spool.pendingRoot, "incomplete-spool.json.123.tmp");
    await writeFile(partial, "{\"partial\":", "utf8");
    const recovery = await new RecoveryManager(runtime.spool).recover({ landing: runtime.landing, jobId: "preflight-crash-1" });
    const pending = await pendingDepth(runtime);
    const landedFiles = (await parquetPaths(runtime.landing.landingRoot)).length;
    const pass = recovery.removed_partials.includes(partial) && pending === 0 && landedFiles === 0 && !(await exists(partial));
    return {
      result: pass ? "PASS" : "FAIL",
      durability_promise: "NONE_BEFORE_SPOOL_FINALIZE",
      incomplete_artifact_removed: !(await exists(partial)),
      finalized_pending_batches: pending,
      malformed_batches_landed: landedFiles,
      false_ack: false
    };
  } finally {
    runtime.owner.stopAllOwned();
  }
}

async function crashAfterSpoolBeforeParquet(root: string) {
  const first = runtimeAt(root, "crash-2-first");
  const batch = await first.spool.finalize(records, "preflight:crash-2", "workstation:preflight", "runtime:preflight");
  await first.spool.verify(batch);
  const pendingBefore = await pendingDepth(first);
  first.owner.stopAllOwned();
  const restarted = runtimeAt(root, "crash-2-restart");
  try {
    const recovery = await new RecoveryManager(restarted.spool).recover({ landing: restarted.landing, jobId: "preflight-crash-2-restart" });
    const verified = await verifyAll(restarted, "preflight-crash-2-readback");
    const pendingAfter = await pendingDepth(restarted);
    const rowsLost = rows - verified.rows;
    return {
      result: pendingBefore === 1 && recovery.recovered_batches.includes(batch.batch_id) && verified.rows === rows && pendingAfter === 0 ? "PASS" : "FAIL",
      pending_before_restart: pendingBefore,
      recovered_batch: recovery.recovered_batches.includes(batch.batch_id),
      rows_verified: verified.rows,
      rows_lost: rowsLost,
      pending_after_restart: pendingAfter
    };
  } finally {
    restarted.owner.stopAllOwned();
  }
}

async function crashMidParquet(root: string) {
  const first = runtimeAt(root, "crash-3-first");
  const batch = await first.spool.finalize(records, "preflight:crash-3", "workstation:preflight", "runtime:preflight");
  await first.spool.verify(batch);
  let settled = false;
  const capture = first.landing.land(batch, "preflight-crash-3-first")
    .then((value) => { settled = true; return { value, error: null }; }, (error: unknown) => { settled = true; return { value: null, error }; });
  let partialFiles = 0;
  let terminated = false;
  const deadline = Date.now() + 120_000;
  while (!settled && Date.now() < deadline) {
    partialFiles = (await parquetPaths(first.landing.landingRoot)).length;
    if (partialFiles > 0 && partialFiles < LANES.length && first.owner.ownedPids().length > 0) {
      first.owner.stopAllOwned("SIGTERM");
      terminated = true;
      break;
    }
    await delay(5);
  }
  const firstAttempt = await capture;
  partialFiles = (await parquetPaths(first.landing.landingRoot)).length;
  const pendingBefore = await pendingDepth(first);
  first.owner.stopAllOwned();
  const restarted = runtimeAt(root, "crash-3-restart");
  try {
    const recovery = await new RecoveryManager(restarted.spool).recover({ landing: restarted.landing, jobId: "preflight-crash-3-restart" });
    const verified = await verifyAll(restarted, "preflight-crash-3-readback");
    const pendingAfter = await pendingDepth(restarted);
    const rowsLost = rows - verified.rows;
    const pass = terminated && firstAttempt.error !== null && partialFiles > 0 && partialFiles < LANES.length && pendingBefore === 1
      && recovery.recovered_batches.includes(batch.batch_id) && verified.rows === rows && pendingAfter === 0;
    return {
      result: pass ? "PASS" : "FAIL",
      process_terminated_mid_capture: terminated,
      partial_files_before_restart: partialFiles,
      expected_files: LANES.length,
      pending_before_restart: pendingBefore,
      recovered_batch: recovery.recovered_batches.includes(batch.batch_id),
      rows_verified: verified.rows,
      rows_lost: rowsLost,
      pending_after_restart: pendingAfter
    };
  } finally {
    restarted.owner.stopAllOwned();
  }
}

async function crashAfterParquetBeforeAck(root: string) {
  const first = runtimeAt(root, "crash-4-first");
  const batch = await first.spool.finalize(records, "preflight:crash-4", "workstation:preflight", "runtime:preflight");
  await first.spool.verify(batch);
  const output = await first.landing.land(batch, "preflight-crash-4-first");
  await first.landing.verify(output.files, "preflight-crash-4-first-readback");
  const beforeHashes = new Map(output.files.map((file) => [file.relative_path, file.sha256]));
  const pendingBefore = await pendingDepth(first);
  first.owner.stopAllOwned();
  const restarted = runtimeAt(root, "crash-4-restart");
  try {
    const recovery = await new RecoveryManager(restarted.spool).recover({ landing: restarted.landing, jobId: "preflight-crash-4-restart" });
    const verified = await verifyAll(restarted, "preflight-crash-4-readback");
    const pendingAfter = await pendingDepth(restarted);
    const hashesStable = (await Promise.all([...beforeHashes].map(async ([relative, digest]) => await sha256File(path.join(restarted.landing.landingRoot, relative)) === digest))).every(Boolean);
    const rowsLost = rows - verified.rows;
    return {
      result: pendingBefore === 1 && recovery.recovered_batches.includes(batch.batch_id) && hashesStable && verified.rows === rows && pendingAfter === 0 ? "PASS" : "FAIL",
      parquet_readback_before_crash: true,
      pending_before_restart: pendingBefore,
      deterministic_files_reused: hashesStable,
      rows_verified: verified.rows,
      rows_lost: rowsLost,
      pending_after_restart: pendingAfter
    };
  } finally {
    restarted.owner.stopAllOwned();
  }
}

async function runOuterWorker(): Promise<void> {
  const attemptPath = path.join(workRoot, "outer-attempt-1.json");
  const runtime = runtimeAt(workRoot, `outer-${process.pid}`);
  try {
    if (!(await exists(attemptPath))) {
      const batch = await runtime.spool.finalize(records, "preflight:outer-1", "workstation:preflight", "runtime:preflight");
      await runtime.spool.verify(batch);
      await atomicWriteJson(attemptPath, { pid: process.pid, started_at: new Date().toISOString(), batch_id: batch.batch_id, rows, state_root: runtime.config.paths.state_root, config_identity: runtime.config.config_identity });
      console.error(JSON.stringify({ type: "OUTER_RESTART_PREFLIGHT_FIRST_EXIT", pid: process.pid, exit_code: 23, pending_batches: await pendingDepth(runtime) }));
      process.exitCode = 23;
      return;
    }
    const first = await readJson<{ pid: number; started_at: string; batch_id: string; rows: number; state_root: string; config_identity: string }>(attemptPath);
    const pendingBefore = await pendingDepth(runtime);
    const recovery = await new RecoveryManager(runtime.spool).recover({ landing: runtime.landing, jobId: "preflight-outer-restart" });
    const verified = await verifyAll(runtime, "preflight-outer-readback");
    const pendingAfter = await pendingDepth(runtime);
    const result = {
      schema_version: "collector-outer-restart-preflight-v1",
      first_pid: first.pid,
      second_pid: process.pid,
      process_restart_occurred: first.pid !== process.pid,
      same_state_root: first.state_root === runtime.config.paths.state_root,
      same_config_identity: first.config_identity === runtime.config.config_identity,
      pending_before_restart_recovery: pendingBefore,
      recovered_batch: recovery.recovered_batches.includes(first.batch_id),
      rows_verified: verified.rows,
      durable_spooled_rows_lost: rows - verified.rows,
      pending_after_recovery: pendingAfter,
      result: first.pid !== process.pid && first.state_root === runtime.config.paths.state_root && first.config_identity === runtime.config.config_identity && pendingBefore === 1
        && recovery.recovered_batches.includes(first.batch_id) && verified.rows === rows && pendingAfter === 0 ? "PASS" : "FAIL"
    };
    await atomicWriteJson(path.join(workRoot, "outer-restart-result.json"), result);
    process.stdout.write(`${JSON.stringify(result)}\n`);
    if (result.result !== "PASS") process.exitCode = 1;
  } finally {
    runtime.owner.stopAllOwned();
  }
}

function runtimeAt(root: string, name: string) {
  const config: RuntimeConfig = {
    ...capture,
    paths: {
      ...capture.paths,
      database_root: path.join(root, "database"),
      state_root: path.join(root, "state"),
      backtest_root: path.resolve("..", "backtest"),
      python_path: pythonPath ?? capture.paths.python_path
    },
    disk: { minimum_free_bytes: 1 }
  };
  const owner = new ProcessOwner(`preflight:${name}`);
  const bridge = new PythonBridge(config, owner);
  const spool = new SpoolStore(path.join(config.paths.state_root, "raw-spool-v1"), config.spool.max_batches, config.spool.max_bytes);
  return { config, owner, bridge, spool, landing: new LandingCoordinator(config, bridge) };
}

async function pendingDepth(runtime: ReturnType<typeof runtimeAt>): Promise<number> {
  return (await runtime.spool.listFinalizedPending()).length;
}

async function verifyAll(runtime: ReturnType<typeof runtimeAt>, jobId: string): Promise<{ files: number; rows: number }> {
  const paths = await parquetPaths(runtime.landing.landingRoot);
  const output = await runtime.bridge.run([
    "verify-capture-files",
    ...paths.flatMap((relative) => ["--relative-path", relative]),
    "--landing-root", runtime.landing.landingRoot
  ], jobId, 600_000, "raw Parquet preflight readback");
  return { files: Number(output.verified_files), rows: Number(output.verified_rows) };
}

async function parquetPaths(root: string): Promise<string[]> {
  if (!(await exists(root))) return [];
  return (await readdir(root, { recursive: true }))
    .map(String)
    .filter((value) => value.endsWith(".parquet"))
    .map((value) => value.replaceAll("\\", "/"))
    .sort();
}

async function exists(target: string): Promise<boolean> {
  try { await access(target); return true; }
  catch (error) { if ((error as NodeJS.ErrnoException).code === "ENOENT") return false; throw error; }
}

async function sha256File(target: string): Promise<string> {
  return createHash("sha256").update(await readFile(target)).digest("hex");
}

function causalViolations(values: NormalizedPublicTrade[]): number {
  return values.filter((value) => Date.parse(value.available_time) < Date.parse(value.received_time)).length;
}

function event(index: number): NormalizedPublicTrade {
  const base = Date.parse("2026-08-21T00:00:00.000Z") + index;
  const { venue, market, symbol } = LANES[index % LANES.length]!;
  return {
    schema_version: "workstation-normalized-public-trade-v1",
    venue,
    market_type: market,
    symbol,
    instrument_id: venue === "deribit" ? `${symbol.slice(0, 3)}-PERPETUAL` : symbol,
    source: "websocket",
    source_channel: "trades",
    source_event_key: `preflight-${venue}-${market}-${index}`,
    source_sequence: index,
    source_ordinal: index,
    exchange_event_time: new Date(base).toISOString(),
    received_time: new Date(base + 10).toISOString(),
    available_time: new Date(base + 11).toISOString(),
    timing_provenance: "OBSERVED_LIVE",
    side: index % 2 ? "sell" : "buy",
    price: 60_000 + index % 100,
    size: 1
  };
}

function rounded(value: number): number { return Math.round(value * 1000) / 1000; }
function delay(ms: number): Promise<void> { return new Promise((resolve) => setTimeout(resolve, ms)); }

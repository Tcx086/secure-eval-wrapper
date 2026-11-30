import { mkdir, mkdtemp, readFile, unlink, writeFile } from "node:fs/promises";
import { execFileSync } from "node:child_process";
import { tmpdir } from "node:os";
import path from "node:path";
import { EventEmitter } from "node:events";
import { PassThrough } from "node:stream";
import { afterEach, expect, it, vi } from "vitest";
import { configIdentity } from "../src/config.js";
import { L2CaptureRun } from "../src/l2-capture.js";
import { PythonBridge } from "../src/python-bridge.js";
import { Supervisor } from "../src/supervisor.js";
import { SpoolStore } from "../src/spool.js";
import { normalizationReadiness, runMicrostructureCapture, tradeFinalAuditTimeoutMs } from "../src/microstructure-capture.js";
import { testConfig, testL2Config, trade } from "./helpers.js";
import * as publication from "../src/fs-safe.js";

afterEach(() => { vi.restoreAllMocks(); vi.useRealTimers(); });

it.each([[21_600_000, 600_000], [86_400_000, 1_800_000]])("uses the explicit final trade audit timeout for %i ms", (duration, timeout) => {
  expect(tradeFinalAuditTimeoutMs(duration)).toBe(timeout);
});

it.each([21_600_000, 86_400_000])("fails closed at the final trade audit timeout for %i ms", async duration => {
  vi.useFakeTimers();
  const child = Object.assign(new EventEmitter(), { stdout: new PassThrough(), stderr: new PassThrough(), kill: vi.fn(), exitCode: null, signalCode: null });
  const owner = { spawn: () => ({ child, owned_pid: 777 }) };
  const bridge = new PythonBridge({ paths: { python_path: "mock", backtest_root: "." } }, owner as any);
  const timeout = tradeFinalAuditTimeoutMs(duration);
  const result = bridge.runModule("backtest.discovery.data.microstructure_trade_audit", [], "trade-final-audit", timeout).catch(error => error);
  child.stdout.write('{"result":"PASS"}');
  await vi.advanceTimersByTimeAsync(timeout - 1);
  expect(child.kill).not.toHaveBeenCalled();
  await vi.advanceTimersByTimeAsync(1);
  expect(child.kill).toHaveBeenCalledExactlyOnceWith("SIGKILL");
  child.emit("close", 0);
  expect(await result).toMatchObject({ message: expect.stringContaining("timeout") });
  expect(vi.getTimerCount()).toBe(0);
});

it("runs twelve explicit lanes with separate storage and keeps L2 running after a trade failure", async () => {
  const scratch = await mkdtemp(path.join(tmpdir(), "cc-"));
  const config = await testL2Config(scratch);
  await writeFile(path.join(scratch, "l2.json"), JSON.stringify(config));
  const profile = JSON.parse(await readFile("config/microstructure-capture-v1.json", "utf8"));
  profile.l2_config = "l2.json";
  const tradeConfig = JSON.parse(await readFile("config/research-first-capture-v2.json", "utf8"));
  tradeConfig.paths = testConfig(scratch).paths;
  tradeConfig.config_identity = configIdentity(tradeConfig);
  await writeFile(path.join(scratch, "trades.json"), JSON.stringify(tradeConfig));
  profile.trade_config = "trades.json";
  const profilePath = path.join(scratch, "profile.json");
  await writeFile(profilePath, JSON.stringify(profile));
  vi.spyOn(SpoolStore.prototype, "listFinalizedPending").mockResolvedValue([]);
  const auditSpy = vi.spyOn(PythonBridge.prototype, "runModule").mockResolvedValue({ result: "PASS", rows: 6, duplicate_native_identities: 0,
    rows_by_lane: Object.fromEntries(["binance", "okx", "bybit"].flatMap((venue) => ["BTCUSDT", "ETHUSDT"].map((symbol) => [`${venue}|perp|${symbol}|TRADE`, 1]))) });
  let l2Done = false;
  const l2Spy = vi.spyOn(L2CaptureRun.prototype, "run").mockImplementation(async function () {
    await new Promise((resolve) => setTimeout(resolve, 20)); l2Done = true;
    return { result: "PASS", capture_result: "PASS", maintenance_result: "PASS", readiness_result: "PENDING_VALIDATION", accounting_result: "PASS", normalization_rejections: 0, normalization_evidence: { complete: true }, lanes: config.venues.flatMap((venue: string) => config.symbols.map((symbol: string) => ({ venue, symbol, sequence_mismatches: 0 }))) } as any;
  });
  let workerCounts: unknown[] = [0, 0, 0];
  let coverageResult = "PASS";
  let expectedDuration = 21_600_000;
  const trades = vi.spyOn(Supervisor.prototype, "runBounded").mockImplementation(async function (this: Supervisor, job, duration, limit, options) {
    expect(duration).toBe(expectedDuration);
    expect(limit).toBe(86_400_000);
    expect(this.config.specialized_workers).toEqual([]);
    expect(this.config.required_lanes).toHaveLength(6);
    expect(this.landing.landingRoot).toContain(path.join("trades", "parquet"));
    expect(options!.retain_batch_history).toBe(false);
    for (const venue of ["binance", "okx", "bybit"] as const) for (const symbol of ["BTCUSDT", "ETHUSDT"]) {
      const event = { ...trade(venue, 1, symbol), received_time: new Date(Date.now() + duration).toISOString(), available_time: new Date(Date.now() + duration).toISOString() };
      options!.on_event!(event, 1);
      await options!.on_batch_landed!({ landing: { rows_by_lane: { [`${venue}|perp|${symbol}|TRADE`]: 1 } } } as any);
    }
    return { state: "HEALTHY", workers: ["binance", "okx", "bybit"].map((venue, i) => ({ venue, market_type: "perp", connected: true, events: 2, normalization_rejections: workerCounts[i], normalization_evidence: { complete: true }, coverage: { result: coverageResult, requested_start: 0, requested_deadline: duration } })) } as any;
  });
  const result = await runMicrostructureCapture(profilePath, "success", 21_600_000);
  expect(result.readiness_result).toBe("PENDING_VALIDATION");
  expect(Object.keys(result.trades.lanes)).toHaveLength(6);
  expect(l2Spy).toHaveBeenCalledTimes(1);
  expect(l2Spy).toHaveBeenCalledWith(21_600_000);
  expect(l2Done).toBe(true);
  expect(result.trades.normalization_rejections).toBe(0);
  expect(result.readiness_blockers).toEqual([]);
  expect(result.trade_audit_result).toBe("PASS");
  expect(result.trade_audit_error).toBeNull();
  expect(auditSpy).toHaveBeenCalledWith("backtest.discovery.data.microstructure_trade_audit", ["--root", expect.any(String)], "trade-final-audit", 600_000);
  expectedDuration = 86_400_000;
  const fresh24h = await runMicrostructureCapture(profilePath, "fresh-24h", expectedDuration);
  expect(fresh24h).toMatchObject({ requested_duration: 86_400_000, readiness_result: "PENDING_VALIDATION" });
  expect(l2Spy).toHaveBeenLastCalledWith(86_400_000);
  expect(auditSpy).toHaveBeenLastCalledWith("backtest.discovery.data.microstructure_trade_audit", ["--root", expect.any(String)], "trade-final-audit", 1_800_000);
  auditSpy.mockRejectedValueOnce(new Error("24H audit timeout"));
  const failed24h = await runMicrostructureCapture(profilePath, "fresh-24h-audit-timeout", expectedDuration);
  expect(failed24h).toMatchObject({ readiness_result: "FAIL", trade_audit_error: "Error: 24H audit timeout", source_changed_during_soak: false });
  expect(failed24h.trades.audit).toMatchObject({ rows: null, duplicate_native_identities: null, invalid_files: null, rows_by_lane: null });
  expect(JSON.parse(await readFile(path.join(failed24h.root, "source-after.json"), "utf8"))).toBeTruthy();
  expect(JSON.parse(await readFile(path.join(failed24h.root, "combined-report.json"), "utf8"))).toEqual(failed24h);
  await expect(runMicrostructureCapture(profilePath, "over-24h", 86_400_001)).rejects.toThrow("invalid combined run id/duration");
  expectedDuration = 21_600_000;
  for (const message of ["Python bridge failed (null): timeout", "Python bridge returned malformed JSON: {"]) {
    auditSpy.mockImplementationOnce(async function () {
      throw new Error(message);
    });
    const failedAudit = await runMicrostructureCapture(profilePath, message.includes("timeout") ? "audit-timeout" : "audit-malformed", 21_600_000);
    expect(failedAudit).toMatchObject({ trade_audit_result: "FAIL", trade_audit_error: `Error: ${message}`, readiness: "FAIL", readiness_result: "FAIL", source_changed_during_soak: false });
    expect(JSON.parse(await readFile(path.join(failedAudit.root, "source-after.json"), "utf8"))).toBeTruthy();
    expect(failedAudit.trades.audit).toMatchObject({ rows: null, duplicate_native_identities: null, invalid_files: null, rows_by_lane: null });
    expect(JSON.parse(await readFile(path.join(failedAudit.root, "combined-report.json"), "utf8"))).toEqual(failedAudit);
  }
  auditSpy.mockResolvedValueOnce({ result: "FAIL", rows: 6, duplicate_native_identities: 1, errors: [] });
  const duplicateAudit = await runMicrostructureCapture(profilePath, "audit-duplicate", 21_600_000);
  expect(duplicateAudit).toMatchObject({ trade_audit_result: "FAIL", readiness_result: "FAIL" });
  expect(duplicateAudit.trades.audit.rows).toBe(6);
  const replaceJson = publication.atomicReplaceJson;
  const publishSpy = vi.spyOn(publication, "atomicReplaceJson").mockImplementation(async (file, value) => {
    if (file.endsWith("trade-audit.json")) throw new Error("injected audit publication failure");
    return replaceJson(file, value);
  });
  auditSpy.mockRejectedValueOnce(new Error("original audit timeout"));
  const publicationFailure = await runMicrostructureCapture(profilePath, "audit-publication-failure", 21_600_000);
  expect(publicationFailure).toMatchObject({ readiness_result: "FAIL", trade_audit_error: "Error: original audit timeout" });
  expect(publicationFailure.finalization_errors).toEqual(["trade-audit publication: Error: injected audit publication failure"]);
  expect(JSON.parse(await readFile(path.join(publicationFailure.root, "combined-report.json"), "utf8"))).toEqual(publicationFailure);
  publishSpy.mockImplementation(async (file, value) => {
    if (file.endsWith("combined-report.json")) throw new Error("injected combined publication failure");
    return replaceJson(file, value);
  });
  auditSpy.mockRejectedValueOnce(new Error("original audit timeout"));
  await expect(runMicrostructureCapture(profilePath, "combined-publication-failure", 21_600_000)).rejects.toThrow("Trade final audit: Error: original audit timeout; combined-report publication: Error: injected combined publication failure");
  expect(JSON.parse(await readFile(path.join(path.dirname(result.root), "combined-publication-failure", "terminal-failure.json"), "utf8")))
    .toMatchObject({ result: "FAIL", readiness_result: "FAIL", stage: "TERMINAL_REPORT_PUBLICATION", pid: process.pid,
      error: expect.stringContaining("original audit timeout") });
  publishSpy.mockImplementation(async (file, value) => {
    if (file.endsWith("l2-report.json")) throw new Error("injected native report publication failure");
    return replaceJson(file, value);
  });
  await expect(runMicrostructureCapture(profilePath, "native-publication-failure", 21_600_000)).rejects.toThrow("injected native report publication failure");
  expect(JSON.parse(await readFile(path.join(path.dirname(result.root), "native-publication-failure", "terminal-failure.json"), "utf8")))
    .toMatchObject({ result: "FAIL", readiness_result: "FAIL", stage: "NATIVE_REPORT_PUBLICATION" });
  publishSpy.mockRestore();
  const writeJson = publication.atomicWriteJson;
  const sourcePublication = vi.spyOn(publication, "atomicWriteJson").mockImplementation(async (file, value) => {
    if (file.endsWith("source-after.json")) throw new Error("injected source hash evidence failure");
    return writeJson(file, value);
  });
  const sourceFailure = await runMicrostructureCapture(profilePath, "source-evidence-failure", 21_600_000);
  expect(sourceFailure).toMatchObject({ readiness_result: "FAIL", source_changed_during_soak: true });
  expect(sourceFailure.finalization_errors).toEqual(["source-after: Error: injected source hash evidence failure"]);
  expect(JSON.parse(await readFile(path.join(sourceFailure.root, "combined-report.json"), "utf8"))).toEqual(sourceFailure);
  sourcePublication.mockRestore();
  // Exercise a real hashing read failure in a disposable repository, never this checkout.
  const sourceRepo = path.join(scratch, "source-repo");
  const sentinel = path.join(sourceRepo, "runtime/src/sentinel.ts");
  await mkdir(path.dirname(sentinel), { recursive: true });
  await mkdir(path.join(sourceRepo, "workstation"));
  await writeFile(sentinel, "export const sourceIdentity = 1;\n");
  const git = (...args: string[]) => execFileSync("git", ["-c", `safe.directory=${sourceRepo.replaceAll("\\", "/")}`, ...args],
    { cwd: sourceRepo, windowsHide: true, stdio: "pipe" });
  git("init"); git("add", "runtime/src/sentinel.ts");
  git("-c", "user.name=Offline test", "-c", "user.email=offline@example.invalid", "commit", "-m", "fixture");
  const originalWorkstation = config.paths.workstation_root;
  config.paths.workstation_root = path.join(sourceRepo, "workstation");
  config.config_identity = configIdentity({ ...config });
  await writeFile(path.join(scratch, "l2.json"), JSON.stringify(config));
  l2Spy.mockImplementationOnce(async () => { await unlink(sentinel); return result.l2 as any; });
  try {
    const hashFailure = await runMicrostructureCapture(profilePath, "source-hash-failure", expectedDuration);
    expect(hashFailure).toMatchObject({ readiness_result: "FAIL", source_changed_during_soak: true });
    expect(hashFailure.finalization_errors).toEqual([expect.stringMatching(/^source-after:.*ENOENT/)]);
    expect(JSON.parse(await readFile(path.join(hashFailure.root, "combined-report.json"), "utf8"))).toEqual(hashFailure);
  } finally {
    config.paths.workstation_root = originalWorkstation;
    config.config_identity = configIdentity({ ...config });
    await writeFile(path.join(scratch, "l2.json"), JSON.stringify(config));
  }
  coverageResult = "FAIL";
  const early = await runMicrostructureCapture(profilePath, "early-backpressure", 21_600_000);
  expect(Object.values(early.trades.lanes).every(lane => lane.captured > 0 && lane.captured === lane.persisted)).toBe(true);
  expect(early.trades.audit.result).toBe("PASS");
  expect(early.capture_result).toBe("FAIL");
  coverageResult = "PASS";
  for (const [name, counts, aggregate] of [["trade-rejected", [0, 1, 0], 1], ["multi-rejected", [2, 3, 0], 5], ["invalid", [0, -1, 0], null]] as const) {
    workerCounts = [...counts];
    const report = await runMicrostructureCapture(profilePath, name, 21_600_000);
    expect(report.capture_result).toBe("PASS");
    expect(report.readiness_result).toBe("FAIL");
    expect(report.trades.normalization_rejections).toBe(aggregate);
    expect(report.readiness_blockers).toContain(aggregate === null ? "INVALID_NORMALIZATION_COUNTERS" : "SOURCE_NORMALIZATION_REJECTIONS");
    expect(JSON.parse(await readFile(path.join(report.root, "combined-report.json"), "utf8"))).toEqual(report);
    const producer = JSON.parse(await readFile(path.join(report.root, "trade-report.json"), "utf8"));
    expect(producer.workers.map((worker: any) => worker.normalization_rejections)).toEqual(counts);
    expect(producer.workers.map((worker: any) => worker.venue)).toEqual(["binance", "okx", "bybit"]);
  }
  workerCounts = [0, 0, 0];
  l2Spy.mockResolvedValueOnce({ result: "FAILED", capture_result: "PASS", maintenance_result: "PASS", readiness_result: "FAIL", normalization_rejections: 1, normalization_evidence: { complete: true }, lanes: config.venues.flatMap((venue: string) => config.symbols.map((symbol: string) => ({ venue, symbol, sequence_mismatches: 0 }))) } as any);
  const rejected = await runMicrostructureCapture(profilePath, "rejected", 21_600_000);
  expect(rejected.result).toBe("FAIL"); expect(rejected.readiness_blockers).toEqual(["SOURCE_NORMALIZATION_REJECTIONS"]);
  l2Spy.mockResolvedValueOnce({ result: "FAILED", capture_result: "FAIL", maintenance_result: "PASS", readiness_result: "FAIL" } as any);
  const l2Failed = await runMicrostructureCapture(profilePath, "l2-failure", 21_600_000);
  expect(l2Failed.capture_result).toBe("FAIL"); expect(Object.values(l2Failed.trades.lanes).every(lane => lane.persisted === 1)).toBe(true);
  let releaseL2!: () => void;
  const l2Release = new Promise<void>(resolve => { releaseL2 = resolve; });
  l2Spy.mockImplementationOnce(async () => { await l2Release; l2Done = true; return { result: "PASS", capture_result: "PASS" } as any; });
  trades.mockImplementationOnce(async function (this: Supervisor, job, duration, limit, options) {
    options!.on_event!({ ...trade("okx", 1), received_time: new Date().toISOString() }, 1);
    await options!.on_fatal!(new Error("injected fatal after traffic"));
    const live = (await readFile(path.join(this.config.paths.state_root, "..", "telemetry.jsonl"), "utf8")).trim().split("\n").map(line => JSON.parse(line)).at(-1);
    expect(live.trades).toMatchObject({ capture_state: "CAPTURE_ABORTED", capture_result: "FAIL", capture_error: expect.stringContaining("injected fatal"), terminal_reason: "trade_pipeline" });
    expect(live.trades.lanes["okx|perp|BTCUSDT|TRADE"].captured).toBe(1);
    expect(l2Done).toBe(false);
    await expect(readFile(path.join(this.config.paths.state_root, "..", "combined-report.json"))).rejects.toMatchObject({ code: "ENOENT" });
    releaseL2();
    throw new Error("injected fatal after traffic");
  });
  l2Done = false;
  const liveFailed = await runMicrostructureCapture(profilePath, "trade-live-failure", 1);
  expect(liveFailed.l2).toMatchObject({ capture_result: "PASS" }); expect(l2Done).toBe(true);
  trades.mockRejectedValueOnce(new Error("trade parser failed"));
  l2Done = false;
  const failed = await runMicrostructureCapture(profilePath, "trade-failure", 1);
  expect(failed.result).toBe("FAIL");
  expect(failed.l2.result).toBe("PASS");
  expect(l2Done).toBe(true);
  await expect(runMicrostructureCapture(profilePath, "success", 1)).rejects.toMatchObject({ code: "EEXIST" });
}, 30_000); // Multiple complete finalization simulations, including durable publication.

it("replays the saved Phase 4C.4.10 counterexample summary against the canonical gate", async () => {
  const saved = JSON.parse(await readFile(new URL("./fixtures/normalization-gate-counterexample.json", import.meta.url), "utf8"));
  const report = { state: "HEALTHY", workers: [0, saved.worker_rejection_sum, 0].map(normalization_rejections => ({ normalization_rejections, normalization_evidence: { complete: true } })) };
  expect(saved.top_level_field_exists).toBe(false);
  expect("normalization_rejections" in report).toBe(false); // Old gate missed this worker rejection.
  expect(saved.current_combined_gate_detects_rejection).toBe(false);
  expect(normalizationReadiness(0, report.workers, true)).toEqual({ normalization_rejections: 1, normalization_result: "FAIL", readiness_blockers: ["SOURCE_NORMALIZATION_REJECTIONS"] });
});

it("requires valid worker evidence, including legacy omissions, and gates both sources", () => {
  // No versioned legacy contract establishes that an omitted counter means zero.
  for (const workers of [undefined, null, {}, [], [{}], [null], ...[-1, NaN, Infinity, "0", null, undefined, 0.5].map(count => [{ normalization_rejections: count }]), [{ normalization_rejections: Number.MAX_SAFE_INTEGER }, { normalization_rejections: 1 }]]) {
    expect(normalizationReadiness(0, workers)).toMatchObject({ normalization_rejections: null, normalization_result: "FAIL", readiness_blockers: expect.arrayContaining(["INVALID_NORMALIZATION_COUNTERS"]) });
  }
  for (const [l2, counts, total, result] of [[0, [0, 0, 0], 0, "PASS"], [0, [0, 1, 0], 1, "FAIL"], [0, [2, 3, 0], 5, "FAIL"], [1, [0, 0, 0], 0, "FAIL"]] as const) {
    expect(normalizationReadiness(l2, counts.map(normalization_rejections => ({ normalization_rejections, normalization_evidence: { complete: true } })), true)).toEqual({ normalization_rejections: total, normalization_result: result, readiness_blockers: result === "FAIL" ? ["SOURCE_NORMALIZATION_REJECTIONS"] : [] });
  }
  for (const l2 of [undefined, null, -1, NaN, Infinity, "0"]) expect(normalizationReadiness(l2, [{ normalization_rejections: 0 }]).normalization_result).toBe("FAIL");
});

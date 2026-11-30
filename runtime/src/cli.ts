import { randomUUID } from "node:crypto";
import { PathAdmissionError } from "./path-admission.js";
import { loadConfig, resolveConfigPath } from "./config.js";
import { LandingCoordinator } from "./landing.js";
import { L2CaptureRun } from "./l2-capture.js";
import { loadL2Config } from "./l2-config.js";
import { ProcessOwner } from "./process-owner.js";
import { runSimplePreflight } from "./preflight.js";
import { PythonBridge } from "./python-bridge.js";
import { createResearchRunContract, prepareResearchRun, runResearchRun } from "./research-run.js";
import { Supervisor } from "./supervisor.js";
import { runMicrostructureCapture, preflightCombinedPaths } from "./microstructure-capture.js";
import { readinessBinding, validateReadiness } from "./readiness.js";
import { runV2Capture, recoverV2Capture, preflightV2Paths } from "./v2-capture.js";

const [command, ...values] = process.argv.slice(2);
const args = parseArgs(values);

if (command === "microstructure-v2-path-preflight" || command === "microstructure-path-preflight") {
  const report = await (command === "microstructure-v2-path-preflight"
    ? preflightV2Paths(pathArg(args, "--root"), requiredArg(args, "--run-id"))
    : preflightCombinedPaths(pathArg(args, "--config"), requiredArg(args, "--run-id"))).catch(error => {
    if (error instanceof PathAdmissionError) return error.report;
    throw error;
  });
  process.stdout.write(`${JSON.stringify(report)}\n`);
  process.exitCode = report.result === "PASS" ? 0 : 1;
} else if (command === "microstructure-v2-recover") {
  const result = await recoverV2Capture(pathArg(args, "--root"));
  process.stdout.write(`${JSON.stringify(result)}\n`);
  process.exitCode = result.result === "FAIL" ? 1 : 0;
} else if (command === "microstructure-v2-capture") {
  const result = await runV2Capture(pathArg(args, "--root"), requiredArg(args, "--run-id"), Number(requiredArg(args, "--duration-ms")), args.get("--producer-barrier-schema"));
  process.stdout.write(`${JSON.stringify(result)}\n`);
  process.exitCode = ["PASS","STOPPED_WITH_EVIDENCE"].includes(String(result.result)) ? 0 : 1;
} else if (command === "readiness-binding") {
  process.stdout.write(`${JSON.stringify((await readinessBinding(pathArg(args, "--root"))).binding)}\n`);
} else if (command === "validate-readiness") {
  const report = await validateReadiness(pathArg(args, "--root"), args.get("--replay-report"), args.get("--memory-report"));
  process.stdout.write(`${JSON.stringify(report)}\n`);
  process.exitCode = report.readiness_result === "PASS" ? 0 : report.readiness_result === "FAIL" ? 1 : 2;
} else if (command === "microstructure-capture") {
  const report = await runMicrostructureCapture(pathArg(args, "--config"), requiredArg(args, "--run-id"), Number(requiredArg(args, "--duration-ms")));
  process.stdout.write(`${JSON.stringify(report)}\n`);
  if (report.readiness_result !== "FAIL") process.exitCode = 2; else process.exitCode = 1;
} else if (command === "l2-capture") {
  const config = await loadL2Config(pathArg(args, "--config"));
  const venue = args.get("--venue");
  const symbol = args.get("--symbol");
  const report = await new L2CaptureRun(
    config,
    requiredArg(args, "--run-id"),
    venue ? [venue as "binance" | "okx" | "bybit"] : config.venues,
    symbol ? [symbol as "BTCUSDT" | "ETHUSDT"] : config.symbols
  ).run(Number(args.get("--duration-ms") ?? "30000"), Number(args.get("--max-messages") ?? String(Number.MAX_SAFE_INTEGER)));
  process.stdout.write(`${JSON.stringify(report)}\n`);
  if (report.readiness_result !== "FAIL") process.exitCode = 2; else process.exitCode = 1;
} else {
const config = await loadConfig(resolveConfigPath(requiredArg(args, "--config")));
if (command === "preflight") {
  const report = await runSimplePreflight(config, Number(args.get("--duration-ms") ?? "120000"));
  process.stdout.write(`${JSON.stringify(report)}\n`);
  if (report.result !== "PASS") process.exitCode = 1;
} else if (command === "foreground") {
  const durationMs = Number(args.get("--duration-ms") ?? "600000");
  if (!Number.isSafeInteger(durationMs) || durationMs <= 0 || durationMs > 86_400_000) throw new Error("invalid foreground duration");
  const instance = `foreground:${randomUUID()}`;
  const owner = new ProcessOwner(instance);
  const bridge = new PythonBridge(config, owner);
  const supervisor = new Supervisor(config, new LandingCoordinator(config, bridge), owner, instance);
  const stop = () => supervisor.gracefulStop();
  process.once("SIGINT", stop);
  process.once("SIGTERM", stop);
  try {
    process.stdout.write(`${JSON.stringify(await supervisor.runBounded("foreground", durationMs, 86_400_000, { acknowledge_after_landing: true, retain_records: false }))}\n`);
  } finally {
    process.removeListener("SIGINT", stop);
    process.removeListener("SIGTERM", stop);
  }
} else if (command === "research-run" || command === "prepare-research-run") {
  const contract = createResearchRunContract({
    run_id: requiredArg(args, "--run-id"),
    config: resolveConfigPath(requiredArg(args, "--config")),
    canonical_commit: requiredArg(args, "--canonical-commit"),
    formal_start: requiredArg(args, "--formal-start"),
    formal_end: requiredArg(args, "--formal-end"),
    state_root: requiredArg(args, "--state-root"),
    landing_root: requiredArg(args, "--landing-root")
  }, config);
  const result = command === "prepare-research-run" ? await prepareResearchRun(config, contract) : await runResearchRun(config, contract);
  process.stdout.write(`${JSON.stringify(result)}\n`);
  if (result.result === "CAPTURE_FAILED" || result.status === "TERMINAL_FATAL_NOOP") process.exitCode = 1;
} else {
  throw new Error(`unknown command ${command ?? ""}`);
}
}

function requiredArg(args: Map<string, string>, name: string): string {
  const value = args.get(name);
  if (!value) throw new Error(`missing ${name}`);
  return value;
}

function pathArg(args: Map<string, string>, name: string): string {
  return resolveConfigPath(requiredArg(args, name));
}

function parseArgs(values: string[]): Map<string, string> {
  const output = new Map<string, string>();
  for (let index = 0; index < values.length; index += 2) {
    const key = values[index];
    const value = values[index + 1];
    if (!key?.startsWith("--") || value === undefined || output.has(key)) throw new Error(`invalid argument at position ${index}`);
    output.set(key, value);
  }
  return output;
}

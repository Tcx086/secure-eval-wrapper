import { execFileSync } from "node:child_process";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { existsSync } from "node:fs";
import { atomicTemporaryPath } from "./fs-safe.js";
import { forensicPath, FORENSIC_TRIGGERS } from "./l2-forensic-ring.js";
import type { L2CaptureConfig } from "./l2-config.js";
import type { RuntimeConfig } from "./config.js";

export function l2Layout(config: Pick<L2CaptureConfig, "paths">, runId: string) {
  return { runRoot: path.join(config.paths.state_root, runId),
    datasetRoot: path.join(config.paths.dataset_root, runId, "parquet"),
    spoolRoot: path.join(config.paths.state_root, runId, "spool") };
}

export interface AdmissionReport {
  result: "PASS" | "FAIL"; classification?: string; message?: string;
  candidate_length: number; longest_expanded_candidate: string;
  root_budgets?: Record<string, { maximum_safe_root_length: number; maximum_safe_run_id_length: number }>;
  [key: string]: unknown;
}

export class PathAdmissionError extends Error {
  readonly code = "V2_PATH_BUDGET_EXCEEDED";
  constructor(readonly report: AdmissionReport) {
    super(`${report.classification}: ${report.message}\n${JSON.stringify(report)}`);
    this.name = "PathAdmissionError";
  }
}

interface Candidate { root_key: string; path: string; kind: string; identity: string }
const hash = "f".repeat(64);
const pid = 0xffffffff;

// A preflight child is read-only, stdlib-only, with no ProcessOwner, source worker,
// journal or run authority. The file lives with the executing source, not an old
// installed Python package or the configurable canonical checkout.
export function checkPathBudget(python: string, request: Record<string, unknown>): AdmissionReport {
  const script = ["../../backtest/discovery/data/capture_paths.py", "../../../backtest/discovery/data/capture_paths.py"]
    .map(relative => fileURLToPath(new URL(relative, import.meta.url))).find(existsSync);
  if (!script) throw new Error("capture path admission module missing");
  const report = JSON.parse(execFileSync(python, ["-B", script], {
    input: JSON.stringify(request), encoding: "utf8", windowsHide: true, maxBuffer: 256 * 1024, timeout: 10_000,
    env: { ...process.env, PYTHONNOUSERSITE: "1", PYTHONDONTWRITEBYTECODE: "1", PYTHONHOME: undefined }
  })) as AdmissionReport;
  if (report.result !== "PASS") throw new PathAdmissionError(report);
  return report;
}

export function admitL2Paths(config: L2CaptureConfig, runId: string,
  combined?: { root: string; runId: string; trades: RuntimeConfig; rawRoot: string }) {
  const layout = l2Layout(config, runId);
  const roots: Record<string, string> = {
    dataset: path.resolve(combined?.root ?? config.paths.dataset_root),
    state: path.resolve(combined?.root ?? config.paths.state_root)
  };
  const nodes: Candidate[] = [];
  const add = (key: string, target: string, kind: string, identity = "", atomic = true) => {
    nodes.push({ root_key: key, path: target, kind, identity });
    if (atomic) nodes.push({ root_key: key,
      path: atomicTemporaryPath(target, pid, Number.MAX_SAFE_INTEGER), kind: `${kind}_TEMP`, identity });
  };
  for (const venue of config.venues) for (const symbol of config.symbols) {
    const lane = `${venue}-${symbol}`;
    for (const folder of ["pending", "commits"])
      add("state", path.join(layout.spoolRoot, lane, folder, `${hash}.json`), "L2_SPOOL", lane);
    const reason = [...FORENSIC_TRIGGERS, "PERIODIC_SPECIMEN", "INVALID_OTHER"].sort((a,b) => b.length-a.length)[0]!;
    add("state", forensicPath(path.join(layout.runRoot, "forensic", lane), 8.64e15, reason, Number.MAX_SAFE_INTEGER), "FORENSIC", lane, false);
  }
  for (const name of ["storage-fatal-incident.json", "status.json", "final-report.json", "normalization-evidence.json"])
    add("state", path.join(layout.runRoot, name), "L2_STATUS");
  add("state", path.join(layout.runRoot, "diagnostics", "bridge.jsonl.previous"), "DIAGNOSTICS", "", false);
  let raw: string[][] = [];
  if (combined) {
    roots.run = path.resolve(combined.root);
    for (const folder of ["producer-receipts", "l2-receipts", "raw-receipts",
      "certification-worker/pending", "certification-worker/states", "certification-worker/failures", "certification-worker/measurements"])
      add("run", path.join(combined.root, folder, `${hash}.json`), "V2_HANDOFF");
    for (const folder of ["mbo-spool", "mbo-recovery"])
      add("run", path.join(combined.root, folder, `${Number.MAX_SAFE_INTEGER}.json`), "MBO_HANDOFF");
    add("run", path.join(combined.trades.paths.state_root, "raw-spool-v1", "pending", `${"f".repeat(32)}.meta.json`), "RAW_SPOOL");
    for (const name of ["init.json", "v2-run-contract.json", "v2-acquisition-terminal.json", "v2-owner-proof.json", "v2-run-certificate.json"])
      add("run", path.join(combined.root, name), "V2_STATUS");
    raw = combined.trades.required_lanes.map(lane => {
      const [venue, market, symbol, family] = lane.split("|");
      return [family!, venue!, market!, symbol!];
    });
    for (const symbol of combined.trades.symbols) {
      for (const family of ["OPTION_INSTRUMENT", "OPTION_STATE", "OPTION_TRADE"])
        raw.push([family, "deribit", "option", symbol]);
      raw.push(["MARKET_STATE", "hyperliquid", "state", symbol]);
    }
  }
  return checkPathBudget(config.paths.python_path, { run_id: combined?.runId ?? runId, roots,
    dataset_suffix: path.relative(roots.dataset!, layout.datasetRoot), venues: config.venues,
    symbols: config.symbols, raw_products: raw,
    ...(combined ? { raw_suffix: path.relative(combined.root, combined.rawRoot) } : {}), node_candidates: nodes });
}

// Standalone persistence/capacity tools have no capture run ID or nested layout.
export function admitWriterPaths(python: string, datasetRoot: string, spoolRoot: string) {
  return checkPathBudget(python, { run_id: "standalone", roots: { dataset: path.resolve(datasetRoot), state: path.resolve(spoolRoot) },
    dataset_suffix: "", venues: ["binance", "okx", "bybit"], symbols: ["BTCUSDT", "ETHUSDT"],
    node_candidates: [{ root_key: "state", path: atomicTemporaryPath(path.join(path.resolve(spoolRoot), "pending", `${hash}.json`), pid, Number.MAX_SAFE_INTEGER),
      kind: "L2_SPOOL_TEMP", identity: "standalone" }] });
}

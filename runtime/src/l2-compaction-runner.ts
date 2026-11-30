import { once } from "node:events";
import path from "node:path";
import { setPriority } from "node:os";
import type { PythonBridge } from "./python-bridge.js";

export const PER_INVOCATION_TIMEOUT_MS = 600_000;
// The 24H backlog already exceeds 256 chunks; retain a finite count ceiling.
// ponytail: 128 children; remeasure before supporting larger undrained histories.
export const FINALIZER_INVOCATION_LIMIT = 128;
// Independent elapsed-time ceiling remains 13 hours, regardless of child count.
export const FINALIZER_TOTAL_BUDGET_MS = 46_800_000;

export interface L2CompactionResult {
  schema_version: "l2-compaction-result-v1";
  compactions: number;
  source_parts: number;
  output_parts: number;
  input_rows: number;
  output_rows: number;
  duplicate_identities: number;
  duplicates_reconciled: number;
  logical_hashes: string[];
  maintenance_quiescent?: boolean;
  selected_group_count?: number;
  eligible_group_count?: number;
  max_groups?: number;
  retired_source_parts?: number;
  obsolete_committed_source_parts?: number;
  planning_progress?: number;
  work?: { outstanding_groups: number; outstanding_parts: number; unplanned_parts: number; backlog_is_lower_bound: boolean };
  finalizer_invocations?: number;
  invocation_results?: Array<Record<string, unknown>>;
  input_manifest?: Record<string, unknown>;
  metrics?: { pid: number; cpu_seconds: number; rss_bytes: number; peak_rss_bytes: number; start_rss_bytes: number };
}

// One invocation owns one child. Busy ticks are skipped, never queued.
export class IndependentCompactionRunner {
  active: Promise<L2CompactionResult> | undefined;
  pid: number | undefined;
  startedAt = 0;
  skippedBusy = 0;
  last: { pid: number | null; started_at: string; ended_at: string | null; exit_code: number | null; signal: string | null; stderr: string; error: string | null; result: L2CompactionResult | null } | undefined;

  constructor(readonly bridge: PythonBridge, readonly datasetRoot: string, readonly timeoutMs = PER_INVOCATION_TIMEOUT_MS,
    readonly finalizerTotalBudgetMs = FINALIZER_TOTAL_BUDGET_MS) {}

  get health(): "HEALTHY" | "DEGRADED" | "FAILED" {
    if (this.last?.error || (this.active && Date.now() - this.startedAt >= this.timeoutMs)) return "FAILED";
    return this.active && Date.now() - this.startedAt >= 30_000 ? "DEGRADED" : "HEALTHY";
  }

  compact(targetBytes = 128 * 1024 * 1024, targetRows = 700_000, force = false, maxGroups = 4): Promise<L2CompactionResult> {
    if (this.active) { this.skippedBusy += 1; return Promise.reject(new Error("COMPACTION_TICK_SKIPPED_BUSY")); }
    if (!Number.isSafeInteger(targetBytes) || targetBytes < 1 || !Number.isSafeInteger(targetRows) || targetRows < 1 || !Number.isSafeInteger(maxGroups) || maxGroups < 1) return Promise.reject(new Error("invalid compaction target"));
    this.startedAt = Date.now();
    this.active = this.execute(targetBytes, targetRows, force, maxGroups).finally(() => { this.active = undefined; });
    return this.active;
  }

  async finalize(targetBytes = 128 * 1024 * 1024, targetRows = 700_000, maxGroups = 4, afterChild?: (result: L2CompactionResult) => Promise<void>): Promise<L2CompactionResult> {
    const invocations: L2CompactionResult[] = [];
    const started = Date.now();
    do {
      if (invocations.length >= FINALIZER_INVOCATION_LIMIT || Date.now() - started >= this.finalizerTotalBudgetMs) throw new Error("COMPACTION_FINALIZER_BUDGET_EXHAUSTED");
      const before = Date.now();
      const result = await this.compact(targetBytes, targetRows, true, maxGroups);
      Object.assign(result, { runtime_ms: Date.now() - before });
      const previous = invocations.at(-1);
      invocations.push(result);
      if (!result.maintenance_quiescent && result.compactions === 0 && !result.retired_source_parts && !result.planning_progress
        && !(previous && ((result.eligible_group_count ?? Infinity) < (previous.eligible_group_count ?? 0)
          || (result.obsolete_committed_source_parts ?? Infinity) < (previous.obsolete_committed_source_parts ?? 0)))) throw new Error("COMPACTION_FINALIZER_NO_PROGRESS");
      await afterChild?.(result);
    } while (!invocations.at(-1)!.maintenance_quiescent);
    const last = invocations.at(-1)!;
    return {
      ...last,
      ...{ per_invocation_timeout_ms: this.timeoutMs, finalizer_invocation_limit: FINALIZER_INVOCATION_LIMIT,
        finalizer_total_budget_ms: this.finalizerTotalBudgetMs, finalizer_total_runtime_ms: Date.now() - started },
      compactions: invocations.reduce((sum, item) => sum + item.compactions, 0),
      source_parts: invocations.reduce((sum, item) => sum + item.source_parts, 0),
      output_parts: invocations.reduce((sum, item) => sum + item.output_parts, 0),
      input_rows: invocations.reduce((sum, item) => sum + item.input_rows, 0),
      output_rows: invocations.reduce((sum, item) => sum + item.output_rows, 0),
      duplicate_identities: invocations.reduce((sum, item) => sum + item.duplicate_identities, 0),
      duplicates_reconciled: invocations.reduce((sum, item) => sum + item.duplicates_reconciled, 0),
      logical_hashes: invocations.flatMap((item) => item.logical_hashes),
      retired_source_parts: invocations.reduce((sum, item) => sum + (item.retired_source_parts ?? 0), 0),
      maintenance_quiescent: true,
      finalizer_invocations: invocations.length,
      invocation_results: invocations.map(({ input_manifest: manifest, ...item }) => ({
        ...item,
        input_manifest: manifest ? { ...manifest, sources: undefined } : undefined
      }))
    };
  }

  async stop(): Promise<void> {
    if (this.pid && this.bridge.owner.isOwned(this.pid)) this.bridge.owner.stopExact(this.pid);
    await this.active?.catch(() => undefined);
  }

  private async execute(targetBytes: number, targetRows: number, force: boolean, maxGroups: number): Promise<L2CompactionResult> {
    const evidence = this.last = { pid: null as number | null, started_at: new Date(this.startedAt).toISOString(), ended_at: null as string | null,
      exit_code: null as number | null, signal: null as string | null, stderr: "", error: null as string | null, result: null as L2CompactionResult | null };
    let timer: NodeJS.Timeout | undefined;
    try {
      const owned = this.bridge.owner.spawn("l2-compaction", this.bridge.config.paths.python_path, [
        "-m", "backtest.discovery.data.l2_persistence", "compact", "--root", this.datasetRoot,
        "--target-bytes", String(targetBytes), "--target-rows", String(targetRows), "--max-groups", String(maxGroups), ...(force ? ["--force"] : [])
      ], {
        cwd: path.dirname(this.bridge.config.paths.backtest_root),
        env: { PYTHONPATH: path.dirname(this.bridge.config.paths.backtest_root), PYTHONNOUSERSITE: "1", PYTHONDONTWRITEBYTECODE: "1", PYTHONHOME: undefined },
        stdio: ["ignore", "pipe", "pipe"]
      });
      this.pid = evidence.pid = owned.owned_pid;
      const closed = once(owned.child, "close") as Promise<[number | null, NodeJS.Signals | null]>;
      let stdout = "", protocolError = "";
      owned.child.stdout?.setEncoding("utf8");
      owned.child.stderr?.setEncoding("utf8");
      owned.child.stdout?.on("data", (chunk: string) => {
        if (stdout.length + chunk.length > 16 * 1024 * 1024) { protocolError = "compactor output limit"; owned.child.kill(); }
        else stdout += chunk;
      });
      owned.child.stderr?.on("data", (chunk: string) => { evidence.stderr = (evidence.stderr + chunk).slice(-1024 * 1024); });
      timer = setTimeout(() => { protocolError = "compactor timeout"; owned.child.kill(); }, this.timeoutMs);
      // Priority is maintenance-only; never change the landing process priority.
      if (process.platform === "win32") { try { setPriority(owned.owned_pid, 19); } catch { /* child may already have exited */ } }
      const [code, signal] = await closed;
      evidence.exit_code = code; evidence.signal = signal;
      if (code !== 0 || protocolError) throw new Error(`${protocolError || "compactor exited"} (${code ?? signal}): ${evidence.stderr}`);
      const result = JSON.parse(stdout) as L2CompactionResult;
      if (result.schema_version !== "l2-compaction-result-v1" || !Number.isSafeInteger(result.compactions) || result.compactions < 0) throw new Error("invalid compaction response");
      const index = (result as L2CompactionResult & { index?: { index_degraded?: boolean; health?: string } }).index;
      if (index?.index_degraded || index?.health === "FAILED") throw new Error("COMPACTION_INDEX_FAILED");
      evidence.result = result;
      return result;
    } catch (error) {
      evidence.error = error instanceof Error ? error.message : String(error);
      throw error;
    } finally {
      clearTimeout(timer);
      evidence.ended_at = new Date().toISOString();
      this.pid = undefined;
    }
  }
}

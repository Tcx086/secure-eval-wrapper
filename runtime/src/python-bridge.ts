import path from "node:path";
import { randomUUID } from "node:crypto";
import { ProcessOwner } from "./process-owner.js";
import { DiagnosticJournal, DiagnosticLines, safeDiagnostic } from "./diagnostics.js";

interface PythonPaths { backtest_root: string; python_path: string }
export interface BridgeDiagnosticContext {
  run_id?: string;
  segment?: unknown;
  operation_id?: string;
  parent_operation_id?: string;
  deadline_monotonic_ms?: number;
  input_summary?: Record<string, unknown>;
  checkpoint?: string;
}

export class PythonBridge {
  constructor(readonly config: { paths: PythonPaths }, readonly owner: ProcessOwner,
    readonly diagnostics?: { directory: string; run_id: string }) {}

  async run(arguments_: string[], jobId: string, timeoutMs = 120_000, label = "Python bridge"): Promise<Record<string, unknown>> {
    return this.runModule("backtest.discovery.data.continuous_trade_spool", arguments_, jobId, timeoutMs, label);
  }

  async runModule(module: string, arguments_: string[], jobId: string, timeoutMs = 120_000, label = "Python bridge", context: BridgeDiagnosticContext = {}): Promise<Record<string, unknown>> {
    const operation = context.operation_id ?? randomUUID();
    const journal = this.diagnostics && new DiagnosticJournal(path.join(this.diagnostics.directory, "bridge.jsonl"));
    const started = performance.now();
    const record = (stage: string, fields: Record<string, unknown> = {}) => journal?.append({
      run_id: this.diagnostics?.run_id, operation_id: operation, parent_operation_id: context.parent_operation_id ?? null,
      segment: context.segment ?? null, runtime_instance_id: this.owner.runtimeInstanceId,
      child_type: module, logical_operation: arguments_[0] ?? null, job_id: jobId, stage,
      elapsed_ms: performance.now() - started, configured_timeout_ms: timeoutMs,
      remaining_parent_ms: context.deadline_monotonic_ms === undefined ? null : Math.max(0, context.deadline_monotonic_ms - performance.now()),
      checkpoint: context.checkpoint ?? null, ...fields });
    record("CALL_START", { input_summary: context.input_summary ?? { argument_count: arguments_.length } });
    try {
      const stdout = await this.execute(["-m", module, ...arguments_], jobId, timeoutMs, label, record, operation);
      record("PARSE_START");
      let result: Record<string, unknown>;
      try { result = JSON.parse(stdout) as Record<string, unknown>; }
      catch { throw new Error(`${label} returned malformed JSON: ${safeDiagnostic(stdout.slice(0, 500))}`); }
      record("PARSE_END", { result: result.verdict ?? result.result ?? "RETURNED", output_identity: result.certificate_hash ?? result.checkpoint_hash ?? null });
      record("CALL_END", { result: "RETURNED" });
      return result;
    } catch (error) { record("CALL_FAILED", { classification: error instanceof Error ? error.name : "Error", error: String(error) }); throw error; }
  }

  private async execute(arguments_: string[], jobId: string, timeoutMs: number, label: string,
    record: (stage: string, fields?: Record<string, unknown>) => void, operation: string): Promise<string> {
    record("SPAWN_REQUEST");
    const owned = this.owner.spawn(jobId, this.config.paths.python_path, arguments_, {
      cwd: path.dirname(this.config.paths.backtest_root),
      env: { PYTHONPATH: path.dirname(this.config.paths.backtest_root), PYTHONNOUSERSITE: "1", PYTHONDONTWRITEBYTECODE: "1", PYTHONHOME: undefined,
        V2_OPERATION_ID: operation, V2_DIAGNOSTICS: this.diagnostics ? "1" : "0" },
      stdio: ["ignore", "pipe", "pipe"]
    });
    let stdout = "";
    let stderr = "";
    let protocolError = "";
    let lastChildStage: string | null = null;
    let stdoutBytes = 0, stderrBytes = 0;
    const closed = new Promise<[number | null]>((resolve) => {
      owned.child.once("error", error => { protocolError ||= String(error); });
      owned.child.once("close", code => resolve([code]));
    });
    owned.child.once("spawn", () => { try { record("CHILD_RUNNING", { pid: owned.owned_pid }); } catch (error) { stop(`diagnostic persistence: ${error}`); } });
    owned.child.once("exit", (code, signal) => { try { record("EXIT_OBSERVED", { pid: owned.owned_pid, exit_code: code, signal }); } catch (error) { protocolError ||= String(error); } });
    const stop = (reason: string) => {
      if (protocolError) return;
      protocolError = reason;
      try { record(reason === "timeout" ? "TIMEOUT" : "TERMINATION", { classification: reason, last_child_stage: lastChildStage, pid: owned.owned_pid, termination_action: "KILL_OWNED_CHILD_HANDLE", stdout_tail: stdout.slice(-2048), stderr_tail: stderr.slice(-2048) }); }
      catch (error) { protocolError += `; diagnostic persistence: ${error}`; }
      // The child handle is the launch identity; never act on a persisted/reused PID.
      if (owned.child.exitCode == null && owned.child.signalCode == null) owned.child.kill("SIGKILL");
    };
    const stages = new DiagnosticLines((line, discarded) => {
      if (!line.startsWith("V2_STAGE ")) return;
      try {
        const value = discarded ? { classification: "TRUNCATED_CHILD_STAGE", discarded_chars: discarded } : JSON.parse(line.slice(9));
        if (typeof value.stage === "string") lastChildStage = value.stage;
        record("CHILD_STAGE", { pid: owned.owned_pid, detail: value });
      } catch (error) { stop(`invalid child diagnostic: ${error}`); }
    });
    owned.child.stdout?.setEncoding("utf8");
    owned.child.stderr?.setEncoding("utf8");
    owned.child.stdout?.on("data", (chunk: string) => {
      if (stdoutBytes === 0) { try { record("STDOUT_FIRST_BYTE"); } catch (error) { stop(`diagnostic persistence: ${error}`); } }
      stdoutBytes += Buffer.byteLength(chunk);
      if (stdoutBytes > 16 * 1024 * 1024) stop("stdout output limit");
      else if (!protocolError) stdout += chunk;
    });
    owned.child.stderr?.on("data", (chunk: string) => {
      if (stderrBytes === 0) { try { record("STDERR_FIRST_BYTE"); } catch (error) { stop(`diagnostic persistence: ${error}`); } }
      stderrBytes += Buffer.byteLength(chunk);
      stderr = (stderr + chunk).slice(-32 * 1024);
      stages.push(chunk);
    });
    const timer = setTimeout(() => stop("timeout"), timeoutMs);
    try {
      try { record("PROCESS_CREATED", { pid: owned.owned_pid, process_started_at: owned.started_at }); }
      catch (error) { stop(`diagnostic persistence: ${error}`); }
      const [code] = await closed;
      stages.flush();
      record("DRAIN_COMPLETE", { pid: owned.owned_pid, exit_code: code, stdout_bytes: stdoutBytes, stderr_bytes: stderrBytes,
        stderr_truncated: stderrBytes > 32 * 1024, classification: protocolError || (code === 0 ? "NORMAL_EXIT" : "ABNORMAL_EXIT"),
        ...(code !== 0 || protocolError ? { stderr_tail: stderr, stdout_tail: stdout.slice(-2048) } : {}) });
      if (code !== 0 || protocolError) throw new Error(`${label} failed (${code}): ${safeDiagnostic(protocolError || stderr.trim() || stdout.trim())}`);
      return stdout;
    } finally { clearTimeout(timer); }
  }
}

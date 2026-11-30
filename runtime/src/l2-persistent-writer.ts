import { once } from "node:events";
import path from "node:path";
import { admitWriterPaths } from "./path-admission.js";
import { createInterface } from "node:readline";
import { setTimeout as delay } from "node:timers/promises";
import type { ChildProcess } from "node:child_process";
import type { PythonBridge } from "./python-bridge.js";
import type { L2LandingOutput } from "./l2-persistence.js";

const PROTOCOL_VERSION = "l2-parquet-writer-v1";
export type L2WriterState = "STARTING" | "READY" | "BUSY" | "FAILED" | "STOPPED";
interface Response {
  protocol_version: string;
  request_id: string | null;
  ok: boolean;
  result?: { outputs?: L2LandingOutput[]; state?: string; metrics?: PythonWriterMetrics };
  error?: string;
}

export interface PythonWriterMetrics {
  pid: number; cpu_seconds: number; rss_bytes: number; peak_rss_bytes: number;
  pyarrow_version: string; arrow_memory_backend: string; arrow_bytes_allocated: number; arrow_max_memory: number;
  arrow_total_bytes_allocated: number; arrow_num_allocations: number; request_count: number; commit_index_size: number;
}

class WriterExitedError extends Error {}

export class PersistentL2Writer {
  state: L2WriterState = "STOPPED";
  spawnCount = 0;
  requestsServed = 0;
  coldStartMs = 0;
  stderr = "";
  pythonMetrics: PythonWriterMetrics | undefined;
  private child: ChildProcess | undefined;
  private pending: { id: string; resolve: (value: Response) => void; reject: (error: Error) => void; timer: NodeJS.Timeout } | undefined;
  private ready: { resolve: () => void; reject: (error: Error) => void } | undefined;
  private startPromise: Promise<void> | undefined;
  private queue: Promise<unknown> = Promise.resolve();
  private requestSequence = 0;
  private consecutiveRestarts = 0;
  private stopping = false;

  constructor(readonly bridge: PythonBridge, readonly spoolRoot: string, readonly datasetRoot: string, readonly maxRestarts = 3) {}

  get pid(): number | undefined { return this.child?.pid; }

  start(jobId = "l2-writer"): Promise<void> {
    if (this.state === "READY" || this.state === "BUSY") return Promise.resolve();
    if (this.startPromise) return this.startPromise;
    this.startPromise = this.spawn(jobId).finally(() => { this.startPromise = undefined; });
    return this.startPromise;
  }

  writeSegments(segmentPaths: readonly string[], jobId: string): Promise<L2LandingOutput[]> {
    if (!segmentPaths.length || segmentPaths.length > 25) return Promise.reject(new Error("persistent writer requires 1-25 segments"));
    return this.enqueue(async () => {
      for (;;) {
        try {
          await this.start(jobId);
          const response = await this.send("write_segments", { segment_paths: segmentPaths }, 600_000);
          const outputs = response.result?.outputs;
          if (!Array.isArray(outputs) || outputs.length !== segmentPaths.length) throw new Error("invalid persistent writer output count");
          this.requestsServed += 1;
          this.consecutiveRestarts = 0;
          return outputs;
        } catch (error) {
          if (!(error instanceof WriterExitedError) || this.consecutiveRestarts >= this.maxRestarts) throw error;
          this.consecutiveRestarts += 1;
          await delay(25 * this.consecutiveRestarts);
        }
      }
    });
  }

  ping(jobId = "l2-writer-ping"): Promise<void> {
    return this.enqueue(async () => { await this.start(jobId); await this.send("ping", {}, 30_000); });
  }

  shutdown(timeoutMs = 2_000): Promise<void> {
    return this.enqueue(async () => {
      if (!this.child || this.state === "STOPPED") return;
      const child = this.child;
      this.stopping = true;
      try {
        await this.send("shutdown", {}, timeoutMs);
        if (child.exitCode === null) await Promise.race([once(child, "exit"), delay(timeoutMs)]);
      } finally {
        if (child.exitCode === null && child.pid && this.bridge.owner.isOwned(child.pid)) this.bridge.owner.stopExact(child.pid);
        this.state = "STOPPED";
        this.child = undefined;
        this.stopping = false;
      }
    });
  }

  private enqueue<T>(operation: () => Promise<T>): Promise<T> {
    const result = this.queue.then(operation, operation);
    this.queue = result.then(() => undefined, () => undefined);
    return result;
  }

  private async spawn(jobId: string): Promise<void> {
    admitWriterPaths(this.bridge.config.paths.python_path, this.datasetRoot, this.spoolRoot);
    this.state = "STARTING";
    const started = process.hrtime.bigint();
    const owned = this.bridge.owner.spawn(jobId, this.bridge.config.paths.python_path, [
      "-m", "backtest.discovery.data.l2_persistence", "serve", "--spool-root", this.spoolRoot, "--root", this.datasetRoot
    ], {
      cwd: path.dirname(this.bridge.config.paths.backtest_root),
      env: { PYTHONPATH: path.dirname(this.bridge.config.paths.backtest_root), PYTHONNOUSERSITE: "1", PYTHONDONTWRITEBYTECODE: "1", PYTHONHOME: undefined },
      stdio: ["pipe", "pipe", "pipe"]
    });
    this.child = owned.child;
    this.spawnCount += 1;
    this.stderr = "";
    owned.child.stderr?.setEncoding("utf8");
    owned.child.stderr?.on("data", (chunk: string) => { if (this.child === owned.child) this.stderr = (this.stderr + chunk).slice(-1024 * 1024); });
    const lines = createInterface({ input: owned.child.stdout! });
    lines.on("line", (line) => { if (this.child === owned.child) this.onLine(line); });
    owned.child.once("error", (error) => { if (this.child === owned.child) this.fail(new WriterExitedError(`L2 writer failed to start: ${error.message}`)); });
    owned.child.once("exit", (code, signal) => { if (this.child === owned.child) this.fail(new WriterExitedError(`L2 writer exited (${code ?? signal}): ${this.stderr.trim()}`)); });
    await new Promise<void>((resolve, reject) => {
      const timer = setTimeout(() => {
        reject(new WriterExitedError("L2 writer READY timeout"));
        if (owned.child.pid && this.bridge.owner.isOwned(owned.child.pid)) this.bridge.owner.stopExact(owned.child.pid);
      }, 30_000);
      this.ready = { resolve: () => { clearTimeout(timer); resolve(); }, reject: (error) => { clearTimeout(timer); reject(error); } };
    });
    this.coldStartMs = Number(process.hrtime.bigint() - started) / 1e6;
  }

  private send(op: string, fields: Record<string, unknown>, timeoutMs: number): Promise<Response> {
    if (!this.child?.stdin || this.state !== "READY") return Promise.reject(new WriterExitedError(`L2 writer is not READY (${this.state})`));
    const requestId = `${process.pid}-${++this.requestSequence}`;
    this.state = "BUSY";
    return new Promise<Response>((resolve, reject) => {
      const timer = setTimeout(() => {
        this.pending = undefined;
        reject(new WriterExitedError(`L2 writer request timed out: ${requestId}`));
        if (this.child?.pid && this.bridge.owner.isOwned(this.child.pid)) this.bridge.owner.stopExact(this.child.pid);
      }, timeoutMs);
      this.pending = { id: requestId, resolve, reject, timer };
      this.child!.stdin!.write(`${JSON.stringify({ protocol_version: PROTOCOL_VERSION, request_id: requestId, op, ...fields })}\n`);
    });
  }

  private onLine(line: string): void {
    let response: Response;
    try { response = JSON.parse(line) as Response; }
    catch { this.abortProtocol(`malformed JSON: ${line.slice(0, 200)}`); return; }
    if (response.protocol_version !== PROTOCOL_VERSION) { this.abortProtocol("protocol version mismatch"); return; }
    if (this.state === "STARTING" && response.request_id === undefined && (response as unknown as { state?: string }).state === "READY") {
      this.state = "READY";
      this.ready?.resolve();
      this.ready = undefined;
      return;
    }
    const pending = this.pending;
    if (!pending || response.request_id !== pending.id) { this.abortProtocol("uncorrelated response"); return; }
    clearTimeout(pending.timer);
    this.pending = undefined;
    this.state = "READY";
    if (response.result?.metrics) this.pythonMetrics = response.result.metrics;
    if (response.ok) pending.resolve(response);
    else pending.reject(new Error(`L2 writer request failed: ${response.error ?? "unknown error"}`));
  }

  private abortProtocol(message: string): void {
    const error = new WriterExitedError(`L2 writer protocol error: ${message}`);
    const child = this.child;
    this.fail(error);
    if (child?.pid && this.bridge.owner.isOwned(child.pid)) this.bridge.owner.stopExact(child.pid);
  }

  private fail(error: WriterExitedError): void {
    this.ready?.reject(error);
    this.ready = undefined;
    if (this.pending) {
      clearTimeout(this.pending.timer);
      this.pending.reject(error);
      this.pending = undefined;
    }
    this.child = undefined;
    this.state = this.stopping ? "STOPPED" : "FAILED";
  }
}

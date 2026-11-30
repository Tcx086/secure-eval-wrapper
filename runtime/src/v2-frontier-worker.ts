import path from "node:path";
import type { OwnedProcess } from "./process-owner.js";
import type { PythonBridge } from "./python-bridge.js";
import { atomicReplaceJson } from "./fs-safe.js";
import { DiagnosticLines, safeDiagnostic } from "./diagnostics.js";

export const FRONTIER_QUEUE_LIMIT = 256;
type Ref = { path: string; role: string };
type Pending = Ref & { id: number; queued: number };

/** Hints only: durable receipts/closed plans repair lost hints. Never awaited by landing. */
export class V2FrontierWorker {
  private readonly queue = new Map<string, Pending>();
  private child?: OwnedProcess;
  private inflight: Pending | undefined;
  private ready = false;
  private paused = false;
  private stopped = false;
  private scheduled = false;
  private writing: Promise<void> | undefined;
  private nextId = 0;
  private timeout?: ReturnType<typeof setTimeout>;
  private readonly timer: ReturnType<typeof setInterval>;
  private closed: Promise<void> = Promise.resolve();
  readonly status = { state: "IDLE", processed_count: 0, failed_count: 0, dropped_count: 0,
    update_latency_ms: 0, last_progress: null as string | null, rebuild_state: "CURRENT",
    last_verified_generation: null as string | null, error: null as string | null };

  constructor(readonly bridge: PythonBridge, readonly root: string, readonly limit = FRONTIER_QUEUE_LIMIT) {
    if (!Number.isSafeInteger(limit) || limit < 1 || limit > FRONTIER_QUEUE_LIMIT) throw new Error("invalid frontier queue bound");
    this.timer = setInterval(() => { void this.publish(); }, 1000);
    this.timer.unref();
  }

  get metrics() {
    const oldest = this.inflight?.queued ?? this.queue.values().next().value?.queued;
    return { schema_version: "v2-frontier-worker-status-v1", ...this.status, queue_depth: this.queue.size + Number(Boolean(this.inflight)),
      queue_limit: this.limit, oldest_pending_age_ms: oldest === undefined ? 0 : Math.max(0, Date.now() - oldest), as_of: new Date().toISOString() };
  }

  enqueue(ref: Ref): boolean {
    if (path.isAbsolute(ref.path) || ref.path.split(/[\\/]/).some(p => p === "..") || ref.path.length > 2048
      || !["data", "marker", "coverage", "checkpoint"].includes(ref.role)) throw new Error("invalid derived frontier reference");
    const key = `${ref.role}\0${ref.path}`;
    if (this.queue.has(key) || (this.inflight?.path === ref.path && this.inflight.role === ref.role)) return true;
    if (this.stopped || this.status.state === "FAILED" || this.queue.size + Number(Boolean(this.inflight)) >= this.limit) {
      this.status.dropped_count++; this.status.rebuild_state = "REQUIRED";
      return false; // The closed plan is the durable catch-up inventory, never this queue.
    }
    this.queue.set(key, { ...ref, id: ++this.nextId, queued: Date.now() });
    this.schedule();
    return true;
  }

  pause() { this.paused = true; }
  resume() { this.paused = false; this.schedule(); }
  verified(generation: string) { this.status.last_verified_generation = generation; this.status.rebuild_state = "VERIFIED"; }

  private schedule() {
    if (this.scheduled || this.paused || this.stopped || this.status.state === "FAILED") return;
    this.scheduled = true;
    setImmediate(() => { this.scheduled = false; try { this.pump(); } catch (error) { this.fail(error); } });
  }

  private pump() {
    if (this.paused || this.stopped || this.status.state === "FAILED" || this.inflight || !this.queue.size) return;
    if (!this.child) { this.start(); return; }
    if (!this.ready) return;
    const [key, item] = this.queue.entries().next().value!;
    this.queue.delete(key); this.inflight = item; this.status.state = "UPDATING";
    this.timeout = setTimeout(() => this.fail(new Error("FRONTIER_UPDATE_TIMEOUT")), 120_000);
    this.child.child.stdin!.write(JSON.stringify({ id: item.id, path: item.path, role: item.role }) + "\n");
  }

  private start() {
    this.status.state = "STARTING";
    this.child = this.bridge.owner.spawn("v2-frontier-index", this.bridge.config.paths.python_path,
      ["-m", "backtest.discovery.data.closed_frontier_index", "worker", "--root", this.root], {
        cwd: path.dirname(this.bridge.config.paths.backtest_root), stdio: ["pipe", "pipe", "pipe"],
        env: { PYTHONPATH: path.dirname(this.bridge.config.paths.backtest_root), PYTHONNOUSERSITE: "1", PYTHONDONTWRITEBYTECODE: "1", PYTHONHOME: undefined }
      });
    const child = this.child.child;
    this.closed = new Promise(resolve => child.once("close", () => {
      clearTimeout(this.timeout); this.ready = false;
      if (!this.stopped) this.fail(new Error("FRONTIER_WORKER_EXITED"));
      resolve();
    }));
    child.on("error", error => this.fail(error));
    child.stdin?.on("error", error => { if (!this.stopped) this.fail(error); });
    // Drain bounded diagnostics; errors never include factual rows or command environment.
    child.stderr?.resume();
    const lines = new DiagnosticLines((line, discarded) => {
      try {
        if (discarded) throw new Error("FRONTIER_PROTOCOL_LIMIT");
        const value = JSON.parse(line);
        if (!this.ready) {
          if (value.state !== "READY" || value.schema_version !== "v2-incremental-frontier-v1") throw new Error("FRONTIER_HANDSHAKE");
          clearTimeout(this.timeout); this.ready = true; this.status.state = "IDLE"; this.schedule(); return;
        }
        if (!this.inflight || value.id !== this.inflight.id || value.state !== "UPDATED" || !Number.isFinite(value.latency_ms)) throw new Error("FRONTIER_UPDATE_FAILED");
        clearTimeout(this.timeout); this.inflight = undefined;
        this.status.processed_count++; this.status.update_latency_ms = value.latency_ms;
        this.status.last_progress = new Date().toISOString(); this.status.state = "IDLE";
        this.schedule();
      } catch (error) { this.fail(error); }
    }, 4096);
    child.stdout?.setEncoding("utf8"); child.stdout?.on("data", (chunk: string) => lines.push(chunk));
    this.timeout = setTimeout(() => this.fail(new Error("FRONTIER_STARTUP_TIMEOUT")), 120_000);
  }

  private fail(error: unknown) {
    if (this.status.state === "FAILED") return;
    clearTimeout(this.timeout); this.status.failed_count++;
    this.status.state = "FAILED"; this.status.rebuild_state = "REQUIRED";
    this.status.error = String(safeDiagnostic(String(error))).slice(0, 512);
    this.child?.child.kill();
    void this.publish();
  }

  private async publish() {
    if (this.writing) return this.writing;
    this.writing = atomicReplaceJson(path.join(this.root, "frontier-index", "status.json"), this.metrics)
      .then(() => {})
      .catch(() => { this.status.error = "FRONTIER_STATUS_WRITE_FAILED"; })
      .finally(() => { this.writing = undefined; });
    return this.writing;
  }

  async stop() {
    this.stopped = true; clearInterval(this.timer); clearTimeout(this.timeout);
    this.child?.child.stdin?.end();
    const timeout = setTimeout(() => this.child?.child.kill("SIGKILL"), 5000);
    try { await this.closed; } finally { clearTimeout(timeout); }
    if (this.status.state !== "FAILED") this.status.state = "STOPPED";
    if (this.queue.size || this.inflight) this.status.rebuild_state = "REQUIRED";
    await this.writing;
    await this.publish();
  }
}

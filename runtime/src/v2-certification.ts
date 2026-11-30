import path from "node:path";
import { access, mkdir, readdir } from "node:fs/promises";
import { atomicReplaceJson, atomicWriteJson, readJson } from "./fs-safe.js";
import { canonicalJson, semanticId, sha256 } from "./identity.js";
import type { PythonBridge } from "./python-bridge.js";

export interface SegmentJob {
  schema_version: "v2-segment-job-v1";
  root: string;
  identity: Record<string, string | number>;
  allow_new_epoch?: boolean;
  previous_identity: Record<string, string | number> | null;
}
export type CertificationState = "READY" | "ACTIVE" | "COMPLETED" | "FAILED" | "BLOCKED_PREDECESSOR" | "TERMINAL_UNCERTIFIED" | "PARTIAL_START";
interface Entry { job: SegmentJob; state: CertificationState; reason: unknown; updated_at: string; certificate_hash?: string; first_failure?: string }
const states: CertificationState[] = ["READY", "ACTIVE", "COMPLETED", "FAILED", "BLOCKED_PREDECESSOR", "TERMINAL_UNCERTIFIED", "PARTIAL_START"];
const idOf = (identity: SegmentJob["identity"]) => semanticId("segment-job", identity).split(":")[1]!;
const runnable = (entry: Entry) => entry.state === "READY" || entry.state === "ACTIVE";

// The immutable job inventory is debt, not queue capacity. Only READY/ACTIVE
// occupy slots; Python still verifies every predecessor and certificate.
export class V2CertificationWorker {
  private running: Promise<void> | undefined;
  private entries = new Map<string, Entry>();
  private failure: string | null = null;
  private maximumLag = 0;
  private admission: Promise<void> = Promise.resolve();
  private lastProgress: string | null = null;
  private active: string | null = null;
  constructor(readonly root: string, readonly bridge: Pick<PythonBridge, "runModule">,
    readonly maxPending = 32, readonly childTimeoutMs = 600_000, readonly continuous = false, readonly sessionStartMs?: number) {
    if (!Number.isSafeInteger(maxPending) || maxPending < 1 || !Number.isSafeInteger(childTimeoutMs) || childTimeoutMs < 1)
      throw new Error("invalid V2 certification resource bound");
  }
  private archived: Record<string,number> = {};
  private oldestArchivedDebtEnd:number|null=null;
  /** Terminal files remain authoritative; bound only the live scheduling cache. */
  archiveCompletedBefore(cutoff:number): void {
    for (const [key,entry] of this.entries) if (!["READY","ACTIVE"].includes(entry.state) && Number(entry.job.identity.end_ms)<cutoff) {
      this.archived[entry.state]=(this.archived[entry.state]??0)+1;
      if (!["COMPLETED","PARTIAL_START"].includes(entry.state)) this.oldestArchivedDebtEnd=Math.min(this.oldestArchivedDebtEnd??Infinity,Number(entry.job.identity.end_ms));
      this.entries.delete(key);
    }
  }
  get status() {
    const entries = [...this.entries.values()], now = Date.now();
    const count = (state: CertificationState) => entries.filter(entry => entry.state === state).length+(this.archived[state]??0);
    const age = (values: Entry[]) => values.length ? Math.max(0, ...values.map(entry => now - Number(entry.job.identity.end_ms))) : 0;
    const debt = entries.filter(entry => !["COMPLETED", "PARTIAL_START"].includes(entry.state)), lag = Math.max(age(debt),this.oldestArchivedDebtEnd===null?0:now-this.oldestArchivedDebtEnd);
    const debtCount=debt.length+Object.entries(this.archived).filter(([state])=>!["COMPLETED","PARTIAL_START"].includes(state)).reduce((n,[,count])=>n+count,0);
    this.maximumLag = Math.max(this.maximumLag, lag);
    return { schema_version: "v2-certification-worker-status-v2", as_of: new Date(now).toISOString(),
      worker_state: this.active ? "ACTIVE" : "IDLE", active_workers: this.active ? 1 : 0,
      runnable_ready: count("READY"), runnable_active: count("ACTIVE"), durable_failed: count("FAILED"),
      blocked_predecessor: count("BLOCKED_PREDECESSOR"), terminal_uncertified: count("TERMINAL_UNCERTIFIED"), partial_start: count("PARTIAL_START"), completed: count("COMPLETED"),
      total_unresolved_debt: debtCount, oldest_runnable_age_ms: age(entries.filter(runnable)), oldest_unresolved_debt_age_ms: lag,
      age_basis: "ELAPSED_SINCE_SEGMENT_END", last_progress_utc: this.lastProgress,
      pending_segments: debtCount, completed_segments: count("COMPLETED"), failed_segments: count("FAILED"),
      validation_lag_ms: lag, maximum_validation_lag_ms: this.maximumLag, max_pending_segments: this.maxPending,
      capacity_basis: "READY_PLUS_ACTIVE", child_timeout_ms: this.childTimeoutMs, failure: this.failure,
      state: this.failure ? "FAILED" : entries.filter(runnable).length >= this.maxPending || lag > 3_600_000 ? "DEGRADED / BACKLOG" : "HEALTHY" };
  }
  submit(job: SegmentJob): Promise<void> {
    const submitted = this.admission.then(() => this.admit(job));
    this.admission = submitted.catch(() => {});
    return submitted;
  }
  recordPartialStart(job: SegmentJob): Promise<void> {
    const written = this.admission.then(async () => {
      if (!this.continuous || !Number.isSafeInteger(this.sessionStartMs)
        || job.schema_version !== "v2-segment-job-v1" || !path.isAbsolute(job.root)
        || !Number.isSafeInteger(job.identity.start_ms) || Number(job.identity.start_ms) % 3_600_000 !== 0
        || Number(job.identity.end_ms) - Number(job.identity.start_ms) !== 3_600_000
        || !(Number(job.identity.start_ms) < this.sessionStartMs! && this.sessionStartMs! < Number(job.identity.end_ms)))
        throw new Error("invalid startup boundary job");
      const id = idOf(job.identity), existing = this.entries.get(id);
      if (existing) {
        if (canonicalJson(existing.job) !== canonicalJson(job) || existing.state !== "PARTIAL_START")
          throw new Error("startup boundary cannot replace prior evidence");
        return;
      }
      try { await atomicWriteJson(this.jobFile(id), job); }
      catch (error) {
        if (!(error instanceof Error) || !error.message.startsWith("immutable target") || canonicalJson(await readJson(this.jobFile(id))) !== canonicalJson(job)) throw error;
      }
      await this.save(id, { job, state: "PARTIAL_START", reason: "PARTIAL_START", updated_at: new Date().toISOString() });
      await this.publishStatus();
    });
    this.admission = written.catch(() => {});
    return written;
  }
  recordUncertified(job: SegmentJob, reason: string): Promise<void> {
    const written = this.admission.then(async () => {
      const id = idOf(job.identity), existing = this.entries.get(id);
      if (existing) {
        if (canonicalJson(existing.job) !== canonicalJson(job)) throw new Error("conflicting uncertified job");
        // Terminal evidence cannot overwrite a verified certificate or an active
        // worker acknowledgement. The run's sticky failure is still retained.
        this.failure ??= reason; await this.publishStatus(); return;
      }
      try { await atomicWriteJson(this.jobFile(id), job); }
      catch (error) {
        if (!(error instanceof Error) || !error.message.startsWith("immutable target") || canonicalJson(await readJson(this.jobFile(id))) !== canonicalJson(job)) throw error;
      }
      this.failure ??= reason;
      await this.save(id, { job, state: "TERMINAL_UNCERTIFIED", reason, updated_at: new Date().toISOString() });
      await this.publishStatus();
    });
    this.admission = written.catch(() => {});
    return written;
  }
  // Called only by the explicitly requested recovery command after bounded
  // preparation has produced this exact freeze. Never retry a FAILED certifier.
  resumePrepared(job: SegmentJob): Promise<void> {
    const resumed = this.admission.then(async () => {
      const id = idOf(job.identity), entry = this.entries.get(id);
      if (!entry) { await this.admit(job); return; }
      if (canonicalJson(entry.job) !== canonicalJson(job)) throw new Error("conflicting resumed identity");
      if (entry.state !== "TERMINAL_UNCERTIFIED" && entry.state !== "BLOCKED_PREDECESSOR") return;
      const result = await this.bridge.runModule("backtest.discovery.data.v2_worker", ["eligibility", "--job", this.jobFile(id)], `v2-resume:${id}`, this.childTimeoutMs);
      if (result.state !== "READY" || [...this.entries.values()].filter(runnable).length >= this.maxPending) return;
      await this.save(id, { ...entry, state: "READY", reason: null, updated_at: new Date().toISOString() });
      await this.publishStatus(); this.start();
    });
    this.admission = resumed.catch(() => {});
    return resumed;
  }
  private async admit(job: SegmentJob): Promise<void> {
    if (job.schema_version !== "v2-segment-job-v1" || !path.isAbsolute(job.root)
      || !Number.isSafeInteger(job.identity.start_ms) || !Number.isSafeInteger(job.identity.end_ms)
      || Number(job.identity.end_ms) <= Number(job.identity.start_ms)) throw new Error("invalid segment job");
    const id = idOf(job.identity), existing = this.entries.get(id);
    if (existing) {
      if (canonicalJson(existing.job) !== canonicalJson(job)) throw new Error("conflicting segment job");
      return;
    }
    try { await atomicWriteJson(this.jobFile(id), job); }
    catch (error) {
      if (!(error instanceof Error) || !error.message.startsWith("immutable target") || canonicalJson(await readJson(this.jobFile(id))) !== canonicalJson(job)) throw error;
    }
    const reason = await this.predecessorBlock(job);
    const full = !reason && [...this.entries.values()].filter(runnable).length >= this.maxPending;
    const state = reason ? "BLOCKED_PREDECESSOR" : full ? "TERMINAL_UNCERTIFIED" : "READY";
    if (full) this.failure ??= "V2_CERTIFICATION_BACKLOG_LIMIT";
    if (reason && !["READY", "ACTIVE", "BLOCKED_PREDECESSOR"].includes(String(reason.predecessor_state))) this.failure ??= "V2_BLOCKED_PREDECESSOR";
    await this.save(id, { job, state, reason: reason ?? (full ? "V2_CERTIFICATION_BACKLOG_LIMIT" : null), updated_at: new Date().toISOString() });
    await this.publishStatus();
    if (full) throw new Error("V2_CERTIFICATION_BACKLOG_LIMIT");
    this.start();
  }
  private async predecessorBlock(job: SegmentJob): Promise<Record<string, unknown> | null> {
    if (!job.previous_identity) return null;
    const previous = this.entries.get(idOf(job.previous_identity));
    let state: string = previous?.state ?? "UNAVAILABLE";
    if (previous?.state === "COMPLETED") return null; // Scheduling only; Python verifies the seal again.
    if (!previous) {
      try { await access(path.join(job.root, "certification", idOf(job.previous_identity), "certificate.json")); return null; }
      catch (error) { if ((error as NodeJS.ErrnoException).code !== "ENOENT") state = "UNREADABLE"; }
    }
    if (job.allow_new_epoch) {
      const result = await this.bridge.runModule("backtest.discovery.data.v2_worker", ["eligibility", "--job", this.jobFile(idOf(job.identity))], `v2-epoch:${idOf(job.identity)}`, this.childTimeoutMs);
      if (result.state === "READY") return null;
    }
    return { identity: job.identity, predecessor: job.previous_identity, predecessor_state: state,
      segment: { start_ms: job.identity.start_ms, end_ms: job.identity.end_ms }, source: job.identity.source ?? null,
      product: job.identity.product ?? null, reason: "EXACT_PREDECESSOR_NOT_VERIFIED" };
  }
  private start(): void {
    if (this.running || ![...this.entries.values()].some(entry => entry.state === "READY")) return;
    this.running = this.drain().catch(error => { this.failure ??= String(error); }).finally(async () => {
      this.active = null;
      await this.publishStatus();
      this.running = undefined;
      this.start();
    });
  }
  private jobFile(id: string): string { return path.join(this.root, "pending", `${id}.json`); }
  private async save(id: string, entry: Entry): Promise<void> {
    const priorFailure = this.entries.get(id)?.first_failure;
    const blockedState = entry.reason && typeof entry.reason === "object" ? (entry.reason as Record<string, unknown>).predecessor_state : null;
    const terminalFailure = entry.state === "FAILED" || entry.state === "TERMINAL_UNCERTIFIED"
      || (entry.state === "BLOCKED_PREDECESSOR" && ["UNAVAILABLE", "UNREADABLE", "INVALID_OR_FAILED", "FAILED", "TERMINAL_UNCERTIFIED"].includes(String(blockedState)));
    if (priorFailure || entry.first_failure || terminalFailure) {
      entry = { ...entry, first_failure: priorFailure ?? entry.first_failure ?? (typeof entry.reason === "string" ? entry.reason : canonicalJson(entry.reason)) };
      this.failure ??= entry.first_failure!;
    }
    const value = { schema_version: "v2-certification-state-v1", id, ...entry };
    await atomicReplaceJson(path.join(this.root, "states", `${id}.json`), { ...value, state_hash: sha256(canonicalJson(value)) });
    this.entries.set(id, entry);
    this.lastProgress = entry.updated_at;
  }
  async recover(recovered: SegmentJob[] = []): Promise<void> {
    if (this.running || this.entries.size) throw new Error("recovery requires an idle new worker");
    try {
      const prior = await readJson<{ failure: string | null; last_progress_utc?: string }>(path.join(this.root, "status.json"));
      if (prior.failure !== null && typeof prior.failure !== "string") throw new Error("invalid durable worker status");
      this.failure = prior.failure; this.lastProgress = prior.last_progress_utc ?? null;
    } catch (error) { if ((error as NodeJS.ErrnoException).code !== "ENOENT") throw error; }
    const failures = new Map<string, string>();
    for (const directory of ["failures", "states", "pending"]) await mkdir(path.join(this.root, directory), { recursive: true });
    for (const name of await this.names("failures")) {
      const record = await readJson<{ result: string; reason: string }>(path.join(this.root, "failures", name));
      if (record.result !== "FAIL" || typeof record.reason !== "string") throw new Error("invalid durable certification failure");
      failures.set(name.slice(0, -5), record.reason); this.failure ??= record.reason;
    }
    for (const name of await this.names("states")) {
      const { state_hash, ...value } = await readJson<Entry & { id: string; state_hash: string; schema_version: string }>(path.join(this.root, "states", name));
      if (value.schema_version !== "v2-certification-state-v1" || sha256(canonicalJson(value)) !== state_hash
        || value.id !== idOf(value.job.identity) || name !== `${value.id}.json` || !states.includes(value.state)) throw new Error("corrupt certification state");
      if (canonicalJson(await readJson(this.jobFile(value.id))) !== canonicalJson(value.job)) throw new Error("certification state/job disagreement");
      if (value.state === "PARTIAL_START" && (!this.continuous || !Number.isSafeInteger(this.sessionStartMs)
        || !(Number(value.job.identity.start_ms) < this.sessionStartMs! && this.sessionStartMs! < Number(value.job.identity.end_ms))
        || Number(value.job.identity.start_ms) % 3_600_000 !== 0 || Number(value.job.identity.end_ms)-Number(value.job.identity.start_ms) !== 3_600_000
        || value.reason !== "PARTIAL_START" || value.first_failure || value.certificate_hash)) throw new Error("corrupt startup boundary state");
      let state = value.state;
      let certificateHash = value.certificate_hash;
      if (state === "COMPLETED" || state === "ACTIVE") {
        const output = await this.bridge.runModule("backtest.discovery.data.v2_worker", ["inspect", "--job", this.jobFile(value.id)], `v2-inspect:${value.id}`, this.childTimeoutMs);
        if (output.state === "COMPLETED" && typeof output.certificate_hash === "string" && /^[0-9a-f]{64}$/.test(output.certificate_hash)) {
          if (certificateHash && certificateHash !== output.certificate_hash) throw new Error("completed certification proof changed");
          state = "COMPLETED"; certificateHash = output.certificate_hash;
        }
        else if (state === "COMPLETED") throw new Error("completed certification proof lost");
        else state = "READY";
      }
      if (failures.has(value.id) && state !== "COMPLETED" && state !== "TERMINAL_UNCERTIFIED") state = "FAILED";
      await this.save(value.id, { job: value.job, state, reason: value.reason, updated_at: value.updated_at,
        ...(value.first_failure ? { first_failure: value.first_failure } : {}),
        ...(certificateHash ? { certificate_hash: certificateHash } : {}) });
    }
    const unique = new Map<string, SegmentJob>();
    const jobs = await Promise.all((await this.names("pending")).map(name => readJson<SegmentJob>(path.join(this.root, "pending", name))));
    for (const job of [...jobs, ...recovered]) {
      const id = idOf(job.identity);
      if (unique.has(id) && canonicalJson(unique.get(id)) !== canonicalJson(job)) throw new Error("conflicting recovery job");
      unique.set(id, job);
    }
    for (const job of [...unique.values()].sort((a, b) => Number(a.identity.start_ms)-Number(b.identity.start_ms))) {
      const id = idOf(job.identity);
      if (this.entries.has(id)) continue;
      if (failures.has(id)) {
        await this.save(id, { job, state: "FAILED", reason: failures.get(id)!, updated_at: new Date().toISOString() });
        continue;
      }
      if ([...this.entries.values()].filter(runnable).length >= this.maxPending) { this.start(); try { await this.finish(); } catch {} }
      await this.submit(job);
    }
    await this.refreshBlocked(true);
    await this.publishStatus(); this.start();
  }
  private async names(directory: string): Promise<string[]> { return (await readdir(path.join(this.root, directory))).filter(name => /^[0-9a-f]{64}\.json$/.test(name)).sort(); }
  async finish(): Promise<void> {
    await this.admission;
    while (this.running) await this.running;
    await this.publishStatus();
    if (this.failure || this.status.total_unresolved_debt) throw new Error(this.failure ?? "V2_PENDING_CERTIFICATION");
  }
  private refreshBlocked(verify = false): Promise<void> {
    // Sharing admission serialization prevents a resumed predecessor chain and
    // a new submission from both taking the same final runnable slot.
    const refreshed = this.admission.then(async () => {
    for (const [id, entry] of this.entries) {
      if (entry.state !== "BLOCKED_PREDECESSOR" || await this.predecessorBlock(entry.job)) continue;
      if ([...this.entries.values()].filter(runnable).length >= this.maxPending) break;
      if (verify) {
        const result = await this.bridge.runModule("backtest.discovery.data.v2_worker", ["eligibility", "--job", this.jobFile(id)], `v2-eligibility:${id}`, this.childTimeoutMs);
        if (result.state !== "READY") continue;
      }
      await this.save(id, { ...entry, state: "READY", reason: null, updated_at: new Date().toISOString() });
    }
    });
    this.admission = refreshed.catch(() => {});
    return refreshed;
  }
  private async drain(): Promise<void> {
    while (true) {
      const selected = [...this.entries].find(([, entry]) => entry.state === "READY");
      if (!selected) return;
      const [id, entry] = selected;
      let completed = false;
      try {
        const reason = await this.predecessorBlock(entry.job);
        if (reason) { await this.save(id, { ...entry, state: "BLOCKED_PREDECESSOR", reason, updated_at: new Date().toISOString() }); continue; }
        await this.save(id, { ...entry, state: "ACTIVE", updated_at: new Date().toISOString() });
        this.active = id; await this.publishStatus();
        const started = Date.now();
        const output = await this.bridge.runModule("backtest.discovery.data.v2_worker", ["certify", "--job", this.jobFile(id)], `v2-certify:${id}`, this.childTimeoutMs);
        if (output.state === "BLOCKED_PREDECESSOR") {
          this.failure ??= "V2_BLOCKED_PREDECESSOR";
          await this.save(id, { ...entry, state: "BLOCKED_PREDECESSOR", reason: output.reason, updated_at: new Date().toISOString() });
        } else {
          if (output.verdict !== "PASS" || typeof output.certificate_hash !== "string" || !/^[0-9a-f]{64}$/.test(output.certificate_hash)) throw new Error("V2_SEGMENT_NOT_PASS");
          await atomicReplaceJson(path.join(this.root, "measurements", `${id}.json`), { identity: entry.job.identity, started_ms: started,
            completed_ms: Date.now(), runtime_ms: output.runtime_ms ?? null, certificate_hash: output.certificate_hash });
          await this.save(id, { ...entry, state: "COMPLETED", reason: null, certificate_hash: output.certificate_hash, updated_at: new Date().toISOString() });
          completed = true;
        }
      } catch (error) {
        this.failure ??= String(error);
        await atomicReplaceJson(path.join(this.root, "failures", `${id}.json`), { result: "FAIL", reason: String(error) });
        await this.save(id, { ...entry, state: "FAILED", reason: String(error), updated_at: new Date().toISOString() });
      } finally { this.active = null; await this.publishStatus(); }
      if (completed) await this.refreshBlocked(true);
    }
  }
  private async publishStatus(): Promise<void> {
    await atomicReplaceJson(path.join(this.root,"status.json"),this.status);
    if (this.continuous) await atomicReplaceJson(path.join(this.root,"recent-states.json"),{
      schema_version:"v2-recent-certification-states-v1",as_of:new Date().toISOString(),
      authority:"WORKER_REPORTED_METADATA_NOT_CERTIFICATE_VERIFICATION",
      entries:[...this.entries.entries()].sort((a,b)=>Number(b[1].job.identity.end_ms)-Number(a[1].job.identity.end_ms)).slice(0,1024)
        .map(([id,entry])=>({schema_version:"v2-certification-state-v1",id,recorded_file:`${id}.json`,...entry}))});
  }
}

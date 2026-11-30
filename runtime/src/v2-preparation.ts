import path from "node:path";
import { randomUUID } from "node:crypto";
import { atomicReplaceJson, readJson } from "./fs-safe.js";
import { canonicalJson, sha256 } from "./identity.js";
import { DiagnosticJournal, DiagnosticLines } from "./diagnostics.js";
import type { PythonBridge } from "./python-bridge.js";
import type { SegmentJob } from "./v2-certification.js";

export const HOUR_PREPARATION_BUDGET_MS = 600_000;
export const PREPARATION_CHILD_TIMEOUT_MS = 120_000;
const MAX_TURNS = 128;
interface Progress { state: string; jobs: SegmentJob[]; failures: Array<{ identity: SegmentJob["identity"]; reason: string; result?: string }>; maintenance: Record<string, unknown>; checkpoint_hash: string; turn: number; frontier_hash: string | null }

// The guardian holds an OS lock and receives EOF if this Node process dies.
// A replacement also takes the turn lock before claiming ownership, so an
// orphaned Python turn cannot overlap it. No saved PID is a termination target.
export async function withPreparationOwner<T>(bridge: PythonBridge, root: string, operation: (ownerId: string) => Promise<T>): Promise<T> {
  const ownerId = randomUUID(), journal = new DiagnosticJournal(path.join(root, "diagnostics", "preparation.jsonl"));
  journal.append({ stage: "OWNER_SPAWN", owner_id: ownerId, run_id: path.basename(root) });
  const child = bridge.owner.spawn(`v2-preparation-owner:${ownerId}`, bridge.config.paths.python_path,
    ["-m", "backtest.discovery.data.v2_preparation", "owner", "--root", root, "--owner", ownerId], {
      cwd: path.dirname(bridge.config.paths.backtest_root), stdio: ["pipe", "pipe", "pipe"],
      env: { PYTHONPATH: path.dirname(bridge.config.paths.backtest_root), PYTHONNOUSERSITE: "1", PYTHONDONTWRITEBYTECODE: "1", PYTHONHOME: undefined }
    });
  let stderr = "", acquired = false, ended = false;
  const closed = new Promise<number | null>(resolve => child.child.once("close", code => { ended = true; resolve(code); }));
  child.child.stdin?.on("error", () => { /* Close/exit is observed through the owned process handle. */ });
  child.child.stderr?.setEncoding("utf8");
  child.child.stderr?.on("data", (chunk: string) => { stderr = (stderr + chunk).slice(-2048); });
  const ready = new Promise<void>((resolve, reject) => {
    const lines = new DiagnosticLines((line, discarded) => {
      try {
        const value = JSON.parse(line);
        if (discarded || value.owner_id !== ownerId || value.state !== "ACTIVE") throw new Error("invalid preparation owner handshake");
        acquired = true; journal.append({ stage: "OWNER_ACQUIRED", ...value }); resolve();
      } catch (error) { reject(error); }
    }, 4096);
    child.child.stdout?.setEncoding("utf8");
    child.child.stdout?.on("data", (chunk: string) => lines.push(chunk));
    child.child.once("error", reject);
    child.child.once("close", code => { if (!acquired) reject(new Error(`preparation owner unavailable (${code}): ${stderr}`)); });
  });
  let timer: ReturnType<typeof setTimeout> | undefined;
  let succeeded = false;
  try {
    await Promise.race([ready, new Promise<never>((_resolve, reject) => { timer = setTimeout(() => reject(new Error("preparation owner startup timeout")), PREPARATION_CHILD_TIMEOUT_MS); })]);
    clearTimeout(timer);
    const result = await operation(ownerId);
    if (ended) throw new Error("preparation owner exited during maintenance");
    succeeded = true;
    return result;
  } finally {
    clearTimeout(timer);
    if (!ended) child.child.stdin?.end(succeeded ? "COMPLETED\n" : "FAILED\n");
    const stop = setTimeout(() => { if (!ended) child.child.kill("SIGKILL"); }, 5000);
    try {
      const code = await closed;
      journal.append({ stage: "OWNER_EXIT", owner_id: ownerId, exit_code: code, result: succeeded && code === 0 ? "COMPLETED" : "FAILED" });
      if (succeeded && code !== 0) throw new Error("preparation owner abnormal exit");
    }
    finally { clearTimeout(stop); }
  }
}

export async function prepareClosedHour(bridge: PythonBridge, root: string, input: string, hour: number,
  boundary: <T>(operation: () => Promise<T>) => Promise<T>, options: { recovery?: boolean; now?: () => number } = {}): Promise<Progress> {
  const now = options.now ?? (() => performance.now()), entered = now();
  const folder = path.dirname(input);
  const plan = await readJson<Record<string, unknown>>(input), planHash = sha256(canonicalJson(plan));
  const attemptFile = path.join(folder, "preparation-attempt.json"), journal = new DiagnosticJournal(path.join(root, "diagnostics", "preparation.jsonl"));
  let prior: Record<string, unknown> | null = null;
  try { prior = await readJson(attemptFile); } catch (error) { if ((error as NodeJS.ErrnoException).code !== "ENOENT") throw error; }
  if (prior) {
    const { state_hash, ...value } = prior;
    if (state_hash !== sha256(canonicalJson(value)) || prior.budget_ms !== HOUR_PREPARATION_BUDGET_MS || prior.child_timeout_ms !== PREPARATION_CHILD_TIMEOUT_MS)
      throw new Error("preparation attempt checkpoint corrupt");
  }
  if (prior && prior.plan_hash !== planHash) throw new Error("preparation attempt input disagreement");
  const newAttempt = !prior || options.recovery === true;
  const attemptId = newAttempt ? randomUUID() : String(prior!.attempt_id);
  const elapsedBefore = newAttempt ? 0 : Math.max(Number(prior!.elapsed_ms) + (prior!.state === "ACTIVE" ? PREPARATION_CHILD_TIMEOUT_MS : 0), Date.now() - Date.parse(String(prior!.started_utc)));
  if (!Number.isFinite(elapsedBefore) || elapsedBefore < 0) throw new Error("invalid preparation budget checkpoint");
  const deadline = entered + HOUR_PREPARATION_BUDGET_MS - elapsedBefore;
  const startedUtc = newAttempt ? new Date().toISOString() : String(prior!.started_utc);
  let lastCheckpoint = prior?.checkpoint_hash ?? null;
  let checkpointFile = typeof prior?.checkpoint_path === "string" ? prior.checkpoint_path : path.join(folder, "preparation-checkpoint.json");
  const record = async (state: string, detail: Record<string, unknown> = {}) => {
    const value = { schema_version: "v2-preparation-attempt-v1", attempt_id: attemptId, plan_hash: planHash,
      hour, started_utc: startedUtc, as_of: new Date().toISOString(), budget_ms: HOUR_PREPARATION_BUDGET_MS,
      child_timeout_ms: PREPARATION_CHILD_TIMEOUT_MS, elapsed_ms: elapsedBefore + now() - entered,
      remaining_ms: Math.max(0, deadline - now()), checkpoint_hash: lastCheckpoint, checkpoint_path: lastCheckpoint ? checkpointFile : null,
      previous_attempt: newAttempt ? prior?.attempt_id ?? null : prior?.previous_attempt ?? null,
      admission: options.recovery ? "EXPLICIT_RECOVERY_BUDGET" : "ORIGINAL_HOUR_BUDGET", state, ...detail };
    await atomicReplaceJson(attemptFile, { ...value, state_hash: sha256(canonicalJson(value)) });
    journal.append({ run_id: path.basename(root), operation_id: attemptId, segment: hour, ...value });
  };
  const admit = async () => {
    // Reserve completion/checkpoint bookkeeping as well as the entire frozen
    // child limit. Never turn a starved child into a shorter accidental timeout.
    if (deadline - now() < PREPARATION_CHILD_TIMEOUT_MS + 1000) {
      await record("DEFERRED_BY_DEADLINE");
      throw new Error("V2_PREPARATION_DEFERRED_BY_DEADLINE");
    }
  };
  await record("BOUNDARY_ENTRY");
  try {
    await admit();
    const result = await boundary(async () => {
      await admit();
      return withPreparationOwner(bridge, root, async ownerId => {
      for (let turn = 0; turn < MAX_TURNS; turn++) {
        await admit();
        await record("ACTIVE", { owner_id: ownerId, invocation: turn });
        // Account for a slow durable state write before creating a subprocess.
        await admit();
        const output = await bridge.runModule("backtest.discovery.data.v2_preparation",
          ["turn", "--root", root, "--input", input, "--owner", ownerId], `v2-hour:${hour}:turn:${turn}`,
          PREPARATION_CHILD_TIMEOUT_MS, "V2 hour preparation", { operation_id: `${attemptId}:${turn}`, parent_operation_id: attemptId,
            segment: hour, deadline_monotonic_ms: performance.now() + Math.max(0, deadline - now()), ...(lastCheckpoint ? { checkpoint: checkpointFile } : {}),
            input_summary: { plan_hash: planHash, max_l2_frontier_identities: 1, max_compaction_groups: 1, max_freeze_identities: 1 } }) as unknown as Progress;
        if (!/^[0-9a-f]{64}$/.test(output.checkpoint_hash) || !Array.isArray(output.jobs) || !Array.isArray(output.failures)
          || !["FRONTIER", "COMPACTION", "FREEZE", "COMPLETED"].includes(output.state)) throw new Error("invalid preparation progress");
        lastCheckpoint = output.checkpoint_hash;
        checkpointFile = path.join(folder, output.state === "FRONTIER" ? "frontier-progress.json" : "preparation-checkpoint.json");
        if (now() > deadline) { await record("BUDGET_EXHAUSTED"); throw new Error("V2_HOUR_PREPARATION_BUDGET_EXHAUSTED"); }
        await record(output.state, { durable_turn: output.turn, owner_id: ownerId, frontier_hash: output.frontier_hash });
        if (output.state === "COMPLETED") return output;
      }
      throw new Error("V2_PREPARATION_TURN_BOUND_REACHED");
    }); });
    if (now() > deadline) { await record("BUDGET_EXHAUSTED"); throw new Error("V2_HOUR_PREPARATION_BUDGET_EXHAUSTED"); }
    await record("COMPLETED");
    if (now() > deadline) throw new Error("V2_HOUR_PREPARATION_BUDGET_EXHAUSTED");
    return result;
  } catch (error) {
    if (!String(error).includes("DEFERRED_BY_DEADLINE")) await record("FAILED", { reason: String(error) });
    throw error;
  }
}

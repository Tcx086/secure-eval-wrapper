import { createHash } from "node:crypto";
import { readFile, readdir } from "node:fs/promises";
import path from "node:path";
import { atomicReplaceJson } from "./fs-safe.js";

export interface ValidationBinding { run_id: string; commit_sha: string; dataset_identity: string; capture_report_identity: string }
type Result = "PASS" | "FAIL" | "INCONCLUSIVE";
const digest = (data: string | Buffer) => createHash("sha256").update(data).digest("hex");
const bound = (value: any, binding: ValidationBinding) => value && Object.entries(binding).every(([key, expected]) => value[key] === expected);

export function sequenceIntegrityBlockers(lanes: unknown): string[] {
  // Only explicit zero counters prove integrity; LIVE recovery cannot erase history.
  return Array.isArray(lanes) && lanes.length > 0 && lanes.every(lane => lane?.sequence_mismatches === 0)
    ? [] : ["SEQUENCE_INTEGRITY_FAILURE"];
}

export function finalReadiness(capture: any, binding: ValidationBinding, replay?: any, memory?: any) {
  const replayResult: Result = bound(replay, binding) && ["PASS", "FAIL", "INCONCLUSIVE"].includes(replay.result) ? replay.result : "INCONCLUSIVE";
  // Versioned, numerical measured-memory contract; incomplete measurements cannot pass.
  const measured = bound(memory, binding) && memory.criteria === "bounded-rss-v1" && Number.isSafeInteger(memory.samples) && memory.samples >= 2
    && Number.isSafeInteger(memory.peak_rss_bytes) && memory.peak_rss_bytes > 0
    && Number.isSafeInteger(memory.rss_limit_bytes) && memory.rss_limit_bytes > 0 && memory.rss_limit_bytes <= 2 * 1024 ** 3 && memory.coverage_complete === true;
  const memoryResult: Result = bound(memory, binding) && memory.result === "FAIL" ? "FAIL"
    : !measured || memory.result !== "PASS" ? "INCONCLUSIVE" : memory.peak_rss_bytes <= memory.rss_limit_bytes ? "PASS" : "FAIL";
  const sequenceBlockers = sequenceIntegrityBlockers(capture.l2?.lanes);
  const accounting = sequenceBlockers.length === 0 && ["capture_result", "maintenance_result", "normalization_result", "accounting_result"].every(key => capture[key] === "PASS");
  const readiness = !accounting || replayResult === "FAIL" || memoryResult === "FAIL" ? "FAIL"
    : replayResult === "PASS" && memoryResult === "PASS" ? "PASS" : "PENDING_VALIDATION";
  return { schema_version: "microstructure-readiness-v1", ...binding, accounting_result: accounting ? "PASS" : "FAIL",
    readiness_blockers: [...new Set([...(capture.readiness_blockers ?? []), ...sequenceBlockers])],
    replay_result: replayResult, memory_result: memoryResult, readiness_result: readiness,
    memory_criteria: "bounded-rss-v1", validation_scope: "POST_RUN_ONLY" };
}

export async function readinessBinding(root: string): Promise<{ capture: any; binding: ValidationBinding }> {
  const raw = await readFile(path.join(root, "combined-report.json"));
  const capture = JSON.parse(raw.toString());
  if (typeof capture.run_id !== "string" || !/^[a-f0-9]{40}$/.test(capture.commit_sha)) throw new Error("invalid capture identity");
  const markers: Array<[string, string]> = [];
  for (const directory of ["l2/parquet/commits", "l2/parquet/compaction/commits"]) {
    let files: string[];
    try { files = await readdir(path.join(root, directory)); }
    catch (error) { if ((error as NodeJS.ErrnoException).code === "ENOENT") continue; throw error; }
    for (const file of files.filter(name => name.endsWith(".json")).sort()) markers.push([`${directory}/${file}`, digest(await readFile(path.join(root, directory, file)))]);
  }
  if (!markers.length) throw new Error("missing authoritative L2 markers");
  return { capture, binding: { run_id: capture.run_id, commit_sha: capture.commit_sha,
    dataset_identity: digest(JSON.stringify(markers)), capture_report_identity: digest(raw) } };
}

export async function validateReadiness(root: string, replayFile?: string, memoryFile?: string) {
  const { capture, binding } = await readinessBinding(root);
  const replayRaw = replayFile ? await readFile(replayFile) : undefined;
  const memoryRaw = memoryFile ? await readFile(memoryFile) : undefined;
  const replay = replayRaw ? JSON.parse(replayRaw.toString()) : undefined;
  const memory = memoryRaw ? JSON.parse(memoryRaw.toString()) : undefined;
  const report = { ...finalReadiness(capture, binding, replay, memory),
    replay_report_identity: replayRaw ? digest(replayRaw) : null,
    memory_report_identity: memoryRaw ? digest(memoryRaw) : null };
  // Detect a changing run/marker set while validating; never edit factual authority.
  if (JSON.stringify((await readinessBinding(root)).binding) !== JSON.stringify(binding)) throw new Error("validation identity changed");
  await atomicReplaceJson(path.join(root, "readiness-report.json"), report);
  return report;
}

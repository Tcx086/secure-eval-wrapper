/** Produce an admitted owner manifest on stdout. Never dispatch or create authority. */
import { randomUUID } from "node:crypto";
import { readFile } from "node:fs/promises";
import { existsSync } from "node:fs";
import path from "node:path";
import { preflightV2Paths } from "../src/v2-capture.js";

const template = JSON.parse(await readFile(process.argv[2]!, "utf8"));
if (template.mode !== "v2-capture" || template.duration_ms !== 14_400_000)
  throw new Error("requires a V2 four-hour owner manifest template");
const qualificationId = randomUUID();
const runId = `s-${qualificationId.replaceAll("-", "").slice(0,16)}`;
if (!process.argv[3] || !path.isAbsolute(process.argv[3])) throw new Error("explicit absolute authority anchor required");
const base = path.resolve(process.argv[3]);
const runRoot = path.join(base, "v2-smoke", runId);
const qualificationRoot = path.join(base, "v2-smoke-evidence", runId);
const evidenceRoot = path.join(qualificationRoot, "owner");
if (existsSync(runRoot) || existsSync(qualificationRoot)) throw new Error("smoke identity already exists");
const admission = await preflightV2Paths(runRoot, runId);
process.stdout.write(JSON.stringify({ ...template, run_id: runId, run_root: runRoot, evidence_root: evidenceRoot,
  authority_anchor: base, smoke_base: path.dirname(runRoot), qualification_root: qualificationRoot,
  qualification_id: qualificationId, purpose: "Fresh 24H V2 pre-retry four-hour integration qualification",
  prepared_utc: new Date().toISOString(), path_admission: admission }, null, 2) + "\n");

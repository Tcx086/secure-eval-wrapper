import { expect, it } from "vitest";
import { finalReadiness } from "../src/readiness.js";
import { readinessBinding, validateReadiness } from "../src/readiness.js";
import { mkdtemp, mkdir, readFile, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import { spawnSync } from "node:child_process";

const binding = { run_id: "r", commit_sha: "a".repeat(40), dataset_identity: "d", capture_report_identity: "c" };
const accounting = { capture_result: "PASS", maintenance_result: "PASS", normalization_result: "PASS", accounting_result: "PASS", l2: { lanes: [{ sequence_mismatches: 0 }] } };
const replay = { ...binding, result: "PASS" };
const memory = { ...binding, criteria: "bounded-rss-v1", samples: 2, peak_rss_bytes: 100, rss_limit_bytes: 200, coverage_complete: true, result: "PASS" };
it("P0-04: final false-PASS matrix", () => {
  for (const [r, m, result] of [
    [undefined, memory, "PENDING_VALIDATION"], [{ ...replay, result: "FAIL" }, memory, "FAIL"],
    [replay, undefined, "PENDING_VALIDATION"], [replay, { ...memory, result: "FAIL" }, "FAIL"],
    [replay, { ...memory, result: "INCONCLUSIVE" }, "PENDING_VALIDATION"], [replay, memory, "PASS"],
    [replay, { ...memory, peak_rss_bytes: 201 }, "FAIL"], [replay, { ...memory, run_id: "other" }, "PENDING_VALIDATION"],
    [{ ...replay, dataset_identity: "stale" }, memory, "PENDING_VALIDATION"],
    [replay, { ...memory, samples: 0 }, "PENDING_VALIDATION"]
  ]) expect(finalReadiness(accounting, binding, r, m).readiness_result).toBe(result);
  expect(finalReadiness({ ...accounting, accounting_result: "FAIL" }, binding, replay, memory).readiness_result).toBe("FAIL");
});
it("writes a run-bound downstream artifact and rejects stale marker evidence", async () => {
  const root = await mkdtemp(path.join(tmpdir(), "wave-a-readiness-"));
  await mkdir(path.join(root, "l2/parquet/commits"), { recursive: true });
  const marker = path.join(root, "l2/parquet/commits/fixture.json");
  await writeFile(marker, '{"files":[]}');
  const capture = JSON.stringify({ ...accounting, run_id: "r", commit_sha: "a".repeat(40) });
  await writeFile(path.join(root, "combined-report.json"), capture);
  const identity = (await readinessBinding(root)).binding;
  const replayPath = path.join(root, "replay.json"), memoryPath = path.join(root, "memory.json");
  await writeFile(replayPath, JSON.stringify({ ...replay, ...identity }));
  await writeFile(memoryPath, JSON.stringify({ ...memory, ...identity }));
  expect((await validateReadiness(root)).readiness_result).toBe("PENDING_VALIDATION");
  const pendingCli = spawnSync(process.execPath, ["--import", "tsx", "src/cli.ts", "validate-readiness", "--root", root], { encoding: "utf8", windowsHide: true });
  expect(pendingCli.status).toBe(2);
  expect(JSON.parse(pendingCli.stdout).readiness_result).toBe("PENDING_VALIDATION");
  expect((await validateReadiness(root, replayPath, memoryPath)).readiness_result).toBe("PASS");
  await writeFile(marker, '{"files":[],"changed":true}');
  expect((await validateReadiness(root, replayPath, memoryPath)).readiness_result).toBe("PENDING_VALIDATION");
  expect(await readFile(path.join(root, "combined-report.json"), "utf8")).toBe(capture);
});

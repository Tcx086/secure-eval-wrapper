import { mkdtemp, readFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import { performance } from "node:perf_hooks";
import { L2CaptureRun } from "../src/l2-capture.js";
import { admitL2Paths } from "../src/path-admission.js";
import { loadL2Config } from "../src/l2-config.js";
import { canonicalJson } from "../src/identity.js";

const config = await loadL2Config(path.resolve("config/l2-research-capture-v1.json"));
const root = await mkdtemp(path.join(tmpdir(), "l2-observability-benchmark-"));
const scoped = { ...config, storage: { minimum_free_bytes: 0 }, paths: { ...config.paths, state_root: root, dataset_root: root } };
admitL2Paths(scoped, "benchmark");
const run = new L2CaptureRun(scoped, "benchmark") as any;
const lanes = [...run.lanes.values()] as any[];
for (const lane of lanes) for (let n = 0; n < 10000; n++) lane.latency.trusted_view_ms.observe((n * 7919 % 10000) / 100);
const summary: number[] = [], serialization: number[] = [], baseline: number[] = [], writes: number[] = [];
for (let n = 0; n < 100; n++) {
  let start = performance.now();
  for (const lane of lanes) lane.latency.trusted_view_ms.summary();
  summary.push(performance.now() - start);
  start = performance.now(); await run.writeStatus(); writes.push(performance.now() - start);
  const status = JSON.parse(await readFile(path.join(root, "benchmark/status.json"), "utf8"));
  start = performance.now(); canonicalJson(status); serialization.push(performance.now() - start);
  delete status.active_index;
  status.lanes = lanes.map(lane => ({ venue: lane.venue, symbol: lane.symbol, spool_pending_parts: 0, ...lane.counters }));
  start = performance.now(); canonicalJson(status); baseline.push(performance.now() - start);
}
const stats = (rows: number[]) => {
  rows.sort((a, b) => a - b);
  return { p50_ms: rows[49], p95_ms: rows[94], p99_ms: rows[98], max_ms: rows[99] };
};
const indexObservations = [];
for (let n = 0; n < 3; n++) {
  run.scheduleIndexObservation(); await run.compactionTask;
  indexObservations.push({ ...run.activeIndex });
}
console.log(JSON.stringify({ rounds: 100, lanes: 6, retained_samples_per_lane: 8192,
  trusted_summary_six_lanes: stats(summary), live_serialization: stats(serialization),
  baseline_serialization: stats(baseline), status_write_including_io: stats(writes),
  index_observations: indexObservations,
  event_loop_comparison: "Not measured: synthetic timings do not establish capture tail impact" }));

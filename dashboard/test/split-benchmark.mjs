import { mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, resolve, join } from 'node:path';
import assert from 'node:assert/strict';
import { createCollectorModel } from '../lib/collector-model.mjs';
import { createResearchModel } from '../lib/research-model.mjs';
import { collectorFixture, researchFixture, NOW } from './split-fixtures.mjs';
const root = mkdtempSync(join(tmpdir(), 'dashboard-split-bench-'));
try {
  collectorFixture(join(root, 'collector')); researchFixture(join(root, 'research'));
  const collector = createCollectorModel({ runRoot: join(root, 'collector'), now: () => NOW });
  const research = createResearchModel({ researchRoot: join(root, 'research'), now: () => NOW });
  const cold = collector.build(), index = research.build(), samples = [];
  for (let i = 0; i < 100; i++) { const start = performance.now(); collector.build(); samples.push(performance.now() - start); }
  samples.sort((a, b) => a - b);
  const report = { synthetic_only: true, collector_cold_ms: cold.build_ms, collector_warm_p95_ms: samples[95], health_generation_ms: samples[95],
    research_index_ms: index.index_build_ms, candidate_max_ms: Math.max(...index.candidates.map(c => c.build_ms)),
    collector_api_bytes: Buffer.byteLength(JSON.stringify(cold)), research_api_bytes: Buffer.byteLength(JSON.stringify(index)) };
  assert.ok(report.collector_api_bytes < 128 * 1024); assert.ok(report.research_api_bytes < 128 * 1024);
  console.log(JSON.stringify(report, null, 2));
} finally { assert.equal(dirname(resolve(root)), resolve(tmpdir())); rmSync(root, { recursive: true, force: true }); }

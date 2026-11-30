import assert from 'node:assert/strict';
import { mkdirSync, writeFileSync } from 'node:fs';
import { resolve, join } from 'node:path';
import { createMicrostructureModel } from '../lib/microstructure-model.mjs';
import { NOW, writeFixture } from './microstructure-fixtures.mjs';

const output = resolve(process.argv[2] ?? '../runtime-state/dashboard-migration-evidence');
mkdirSync(output, { recursive: true });
const root = join(output, 'benchmark-fixture'); writeFixture(root);
const builder = createMicrostructureModel({ runRoot: root, now: () => NOW });
for (let i = 0; i < 100; i++) builder.build();
global.gc?.();
const initial = process.memoryUsage(), bytes = builder.metrics.bytes_read, samples = [];
let peakHeap = initial.heapUsed, peakRss = initial.rss;
for (let i = 0; i < 10000; i++) {
  const start = performance.now(); builder.build(); samples.push(performance.now() - start);
  if (i % 100 === 0) { const memory = process.memoryUsage(); peakHeap = Math.max(peakHeap, memory.heapUsed); peakRss = Math.max(peakRss, memory.rss); }
}
global.gc?.();
const final = process.memoryUsage(); samples.sort((a, b) => a - b);
assert.equal(builder.metrics.bytes_read, bytes); assert.equal(builder.metrics.opens, builder.metrics.closes);
assert.ok(builder.metrics.cache_entries <= 12); assert.ok(peakHeap - initial.heapUsed < 128 * 1024 ** 2); assert.ok(peakRss - initial.rss < 128 * 1024 ** 2);
const report = { builds: samples.length, p50_ms: samples[5000], p95_ms: samples[9500], p99_ms: samples[9900], initial, final, peak_heap: peakHeap, peak_rss: peakRss,
  reader: builder.metrics, bytes_reread_during_benchmark: builder.metrics.bytes_read - bytes, open_handles_remaining: builder.metrics.opens - builder.metrics.closes, memory: 'BOUNDED' };
writeFileSync(join(output, 'model-benchmark.json'), JSON.stringify(report, null, 2)); console.log(JSON.stringify(report));

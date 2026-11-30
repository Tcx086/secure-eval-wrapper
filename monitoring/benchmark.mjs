import { performance } from 'node:perf_hooks';
import { mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { createCollectorModel } from '../dashboard/lib/collector-model.mjs';
import { collectorFixture, NOW } from '../dashboard/test/split-fixtures.mjs';
import { heartbeat } from './contract.mjs';
import { HeartbeatStore } from './store.mjs';
import { RemoteHealthEvaluator } from './evaluator.mjs';
import { createReceiver } from './receiver.mjs';
import { requestJson } from './http.mjs';
import { sample, TOKEN, listen } from './test/fixtures.mjs';

const root = mkdtempSync(join(tmpdir(), 'monitor-benchmark-'));
let server;
try {
  collectorFixture(join(root, 'run'));
  const model = createCollectorModel({ runRoot: join(root, 'run'), collectorId: 'laptop-1', now: () => NOW });
  const store = new HeartbeatStore({ file: join(root, 'state.json'), collectorIds: ['laptop-1'] });
  const evaluator = new RemoteHealthEvaluator({ store, now: () => NOW + 1000 });
  const measure = async fn => {
    const samples = [];
    for (let i = 0; i < 100; i++) { const start = performance.now(); await fn(i); samples.push(performance.now() - start); }
    samples.sort((a, b) => a - b);
    return { median_ms: +samples[50].toFixed(3), p95_ms: +samples[95].toFixed(3) };
  };
  const cold = performance.now(); const payload = heartbeat(model.build().health);
  const coldMs = performance.now() - cold;
  const generation = await measure(() => heartbeat(model.build().health));
  const write = await measure(i => evaluator.receive(sample(NOW + i)));
  const evaluation = await measure(() => evaluator.evaluate('laptop-1'));
  server = createReceiver({ evaluator, token: TOKEN }); const url = await listen(server);
  const api = await measure(() => requestJson(`${url}/collectors/laptop-1/status`, { token: TOKEN }));
  console.log(JSON.stringify({ fixture: 'SYNTHETIC_ONLY', iterations: 100, payload_bytes: Buffer.byteLength(JSON.stringify(payload)),
    payload_generation_cold_ms: +coldMs.toFixed(3), payload_generation: generation, receiver_write_fsync: write,
    state_evaluation: evaluation, status_api: api }, null, 2));
} finally {
  if (server) await new Promise(resolve => server.close(resolve));
  rmSync(root, { recursive: true, force: true });
}

import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { mkdtemp, readFile, rm, stat, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { createDashboardServer, HOST } from '../server.mjs';

const realRoot = process.env.DASHBOARD_STATE_ROOT;
const sourceNames = ['current-run.json', 'health.json', 'watermarks.json'];

async function digest(path) {
  const [content, metadata] = await Promise.all([readFile(path), stat(path)]);
  return `${createHash('sha256').update(content).digest('hex')}:${metadata.mtimeMs}`;
}

async function snapshots(root) {
  return Object.fromEntries(await Promise.all(sourceNames.map(async name => [name, await digest(join(root, name))])));
}

async function fetchDashboard(root) {
  const server = createDashboardServer({ stateRoot: root });
  await new Promise((resolve, reject) => { server.once('error', reject); server.listen(0, HOST, resolve); });
  try {
    const response = await fetch(`http://${HOST}:${server.address().port}/api/dashboard`);
    assert.equal(response.status, 200);
    return await response.json();
  } finally {
    await new Promise(resolve => server.close(resolve));
  }
}

const syntheticRoot = await mkdtemp(join(tmpdir(), 'f1-dashboard-smoke-'));
try {
  const now = new Date();
  await Promise.all([
    writeFile(join(syntheticRoot, 'current-run.json'), JSON.stringify({
      status: 'RUNNING',
      process_started_at: new Date(now.getTime() - 60_000).toISOString(),
      collection_started_at: new Date(now.getTime() - 60_000).toISOString(),
      controlled_restart_at: new Date(now.getTime() + 3_600_000).toISOString(),
      expected_end: new Date(now.getTime() + 7_200_000).toISOString()
    })),
    writeFile(join(syntheticRoot, 'health.json'), JSON.stringify({
      timestamp: now.toISOString(), process_alive: true, worker_states: [], events_received: 42,
      rows_landed: 42, files_written: 2, queue_depth: 0, spool_depth: 0, disk_free: 1024
    })),
    writeFile(join(syntheticRoot, 'watermarks.json'), JSON.stringify({ schema_version: 'watermarks-v4', lanes: [] }))
  ]);
  const synthetic = await fetchDashboard(syntheticRoot);
  assert.equal(synthetic.run.active, true);
  assert.equal(synthetic.pipeline.events_received.value, 42);
  console.log('SYNTHETIC_SMOKE=PASS');

  if (realRoot) {
    const before = await snapshots(realRoot);
    const real = await fetchDashboard(realRoot);
    assert.deepEqual(await snapshots(realRoot), before);
    assert.equal(typeof real.run.status, 'string');
    console.log('REAL_RUNTIME_STATE_READONLY_SMOKE=PASS');
    console.log(`REAL_FILES_HASHED=${sourceNames.length}`);
    console.log(`F1_STATUS=${real.run.status}`);
    console.log(`LANES=${real.lanes.length}`);
  } else {
    console.log('REAL_RUNTIME_STATE_READONLY_SMOKE=SKIPPED_NOT_REQUESTED');
  }
} finally {
  await rm(syntheticRoot, { recursive: true, force: true });
}

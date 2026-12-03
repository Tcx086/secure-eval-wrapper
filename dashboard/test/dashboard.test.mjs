import test, { after } from 'node:test';
import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { mkdtemp, mkdir, readFile, rm, stat, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { buildDashboard } from '../lib/model.mjs';
import { whitelistedPath } from '../lib/readers.mjs';
import { argumentsFrom, createDashboardServer, HOST } from '../server.mjs';

const NOW = Date.parse('2026-08-15T12:00:00.000Z');
const roots = [];
const projectRoot = dirname(dirname(fileURLToPath(import.meta.url)));

after(async () => {
  await Promise.all(roots.map(root => rm(root, { recursive: true, force: true })));
});

async function fixtureRoot() {
  const root = await mkdtemp(join(tmpdir(), 'f1-dashboard-test-'));
  roots.push(root);
  return root;
}

async function put(root, relativePath, value) {
  const path = join(root, relativePath);
  await mkdir(dirname(path), { recursive: true });
  await writeFile(path, typeof value === 'string' ? value : JSON.stringify(value));
  return path;
}

const currentRun = (overrides = {}) => ({
  schema_version: 'f1-current-run-v1',
  status: 'RUNNING',
  process_started_at: '2026-08-15T06:00:00.000Z',
  collection_started_at: '2026-08-15T06:00:00.000Z',
  controlled_restart_at: '2026-08-15T18:00:00.000Z',
  expected_end: '2026-08-16T06:00:00.000Z',
  ...overrides
});

const health = (overrides = {}) => ({
  timestamp: '2026-08-15T12:00:00.000Z',
  process_alive: true,
  worker_states: [
    { venue: 'binance', market_type: 'perp', state: 'CONNECTED_ACTIVE' },
    { venue: 'deribit', market_type: 'spot', state: 'CONNECTED_NO_EVENTS' },
    { venue: 'broken', market_type: 'spot', state: 'FAILED' }
  ],
  events_received: 42,
  rows_landed: 40,
  files_written: 2,
  queue_depth: 1,
  spool_depth: 0,
  last_event_by_lane: { 'binance|perp|BTCUSDT|TRADE': '2026-08-15T11:59:59.000Z' },
  last_landing_time: '2026-08-15T11:59:58.000Z',
  disk_free: 1024,
  ...overrides
});

const watermarks = () => ({
  schema_version: 'watermarks-v4',
  lanes: [
    { lane_id: 'binance|perp|BTCUSDT|TRADE', quality: 'HEALTHY', observed_watermark: '2026-08-15T11:59:59.000Z', landed_watermark: '2026-08-15T11:59:58.000Z' },
    { lane_id: 'binance|spot|ETHUSDT|TRADE', quality: 'DEGRADED', observed_watermark: null, landed_watermark: null }
  ]
});

test('a fatal worker remains failed even when its last event is recent', async () => {
  const root = await fixtureRoot();
  await putRuntime(root, currentRun(), health({worker_states:[{venue:'binance',market_type:'perp',state:'FAILED'}]}));
  const pipeline = (await buildDashboard(root, {now:NOW})).pipeline;
  assert.equal(pipeline.failed_workers.value, 1);
  assert.equal(pipeline.active_workers.value, 0);
});

async function putRuntime(root, run = currentRun(), healthValue = health(), watermarkValue = watermarks()) {
  await Promise.all([
    put(root, 'current-run.json', run),
    put(root, 'health.json', healthValue),
    put(root, 'watermarks.json', watermarkValue)
  ]);
}

async function withServer(root, callback) {
  const server = createDashboardServer({ stateRoot: root });
  await new Promise((resolve, reject) => {
    server.once('error', reject);
    server.listen(0, HOST, resolve);
  });
  try {
    await callback(`http://${HOST}:${server.address().port}`);
  } finally {
    await new Promise(resolve => server.close(resolve));
  }
}

async function fingerprint(path) {
  const [content, metadata] = await Promise.all([readFile(path), stat(path)]);
  return { hash: createHash('sha256').update(content).digest('hex'), mtime: metadata.mtimeMs };
}

test('1. current-run RUNNING is active', async () => {
  const root = await fixtureRoot();
  await putRuntime(root);
  const dashboard = await buildDashboard(root, { now: NOW });
  assert.equal(dashboard.run.status, 'RUNNING');
  assert.equal(dashboard.run.active, true);
});

test('2. completed run is not active', async () => {
  const root = await fixtureRoot();
  await putRuntime(root, currentRun({ status: 'PASS' }));
  assert.equal((await buildDashboard(root, { now: NOW })).run.active, false);
});

test('3. expired running file is not active', async () => {
  const root = await fixtureRoot();
  await putRuntime(root, currentRun({ expected_end: '2026-08-15T11:00:00.000Z' }));
  assert.equal((await buildDashboard(root, { now: NOW })).run.active, false);
});

test('4. missing current-run fails visibly', async () => {
  const root = await fixtureRoot();
  const dashboard = await buildDashboard(root, { now: NOW });
  assert.equal(dashboard.run.status, 'NO_ACTIVE_F1');
  assert.equal(dashboard.run.active, false);
  assert.match(dashboard.alerts[0].message, /current-run/);
});

test('5. health snapshot maps factual counters and worker states', async () => {
  const root = await fixtureRoot();
  await putRuntime(root);
  const pipeline = (await buildDashboard(root, { now: NOW })).pipeline;
  assert.equal(pipeline.active_workers.value, 1);
  assert.equal(pipeline.connected_no_event_workers.value, 1);
  assert.equal(pipeline.failed_workers.value, 1);
  assert.equal(pipeline.events_received.value, 42);
  assert.equal(pipeline.rows_landed.value, 40);
  assert.equal(pipeline.files_written.value, 2);
});

test('5b. recent and old worker events both retain explicit FAILED states', async () => {
  const root = await fixtureRoot();
  await putRuntime(root, currentRun(), health({
    worker_states: [
      { venue: 'binance', market_type: 'perp', state: 'FAILED' },
      { venue: 'deribit', market_type: 'perp', state: 'FAILED' }
    ],
    last_event_by_lane: {
      'binance|perp|BTCUSDT|TRADE': '2026-08-15T11:59:59.000Z',
      'deribit|perp|BTCUSDT|TRADE': '2026-08-15T05:00:00.000Z'
    }
  }));
  const pipeline = (await buildDashboard(root, { now: NOW })).pipeline;
  assert.equal(pipeline.active_workers.value, 0);
  assert.equal(pipeline.failed_workers.value, 2);
});

test('6. missing health never fabricates zero', async () => {
  const root = await fixtureRoot();
  await put(root, 'current-run.json', currentRun());
  const pipeline = (await buildDashboard(root, { now: NOW })).pipeline;
  assert.equal(pipeline.events_received.value, null);
  assert.equal(pipeline.active_workers.value, null);
  assert.equal(pipeline.events_received.state, 'UNAVAILABLE');
});

test('7. lane list uses every persisted lane without a frozen cardinality', async () => {
  const root = await fixtureRoot();
  await putRuntime(root);
  const lanes = (await buildDashboard(root, { now: NOW })).lanes;
  assert.equal(lanes.length, 2);
  assert.deepEqual(lanes.map(lane => lane.market_type), ['perp', 'spot']);
  assert.equal(lanes[0].last_event, '2026-08-15T11:59:59.000Z');
});

test('8. live health is stale after the five-minute grace', async () => {
  const root = await fixtureRoot();
  await putRuntime(root, currentRun(), health({ timestamp: '2026-08-15T11:54:59.000Z' }));
  const dashboard = await buildDashboard(root, { now: NOW });
  assert.equal(dashboard.sources.health.state, 'STALE');
  assert.match(dashboard.alerts.find(alert => /overdue/.test(alert.message)).message, /overdue/);
});

test('9. clocks are derived from current-run timestamps', async () => {
  const root = await fixtureRoot();
  await putRuntime(root);
  const run = (await buildDashboard(root, { now: NOW })).run;
  assert.equal(run.process_uptime_ms, 6 * 3_600_000);
  assert.equal(run.restart_remaining_ms, 6 * 3_600_000);
  assert.equal(run.run_remaining_ms, 18 * 3_600_000);
});

test('10. malformed JSON does not crash model creation', async () => {
  const root = await fixtureRoot();
  await put(root, 'current-run.json', '{broken');
  await put(root, 'health.json', '{broken');
  const dashboard = await buildDashboard(root, { now: NOW });
  assert.equal(dashboard.run.status, 'NO_ACTIVE_F1');
  assert.equal(dashboard.pipeline.events_received.value, null);
});

for (const [number, method] of [[11, 'POST'], [12, 'PUT'], [13, 'DELETE']]) {
  test(`${number}. ${method} returns 405`, async () => {
    const root = await fixtureRoot();
    await withServer(root, async base => {
      const response = await fetch(`${base}/api/dashboard`, { method });
      assert.equal(response.status, 405);
      assert.equal(response.headers.get('allow'), 'GET, HEAD');
    });
  });
}

test('14. traversal cannot escape fixed routes or state root', async () => {
  const root = await fixtureRoot();
  assert.throws(() => whitelistedPath(root, '..', 'secret.json'), /PATH_OUTSIDE_STATE_ROOT/);
  await withServer(root, async base => {
    const response = await fetch(`${base}/..%2fserver.mjs`);
    assert.equal(response.status, 404);
    assert.doesNotMatch(await response.text(), /createDashboardServer/);
  });
});

const runtimeFiles = ['server.mjs', 'lib/freshness.mjs', 'lib/model.mjs', 'lib/readers.mjs'];

test('15. runtime source has no filesystem write API', async () => {
  const source = (await Promise.all(runtimeFiles.map(file => readFile(join(projectRoot, file), 'utf8')))).join('\n');
  const forbidden = new RegExp(`\\b(${['write', 'append', 'truncate'].map(name => `${name}File`).join('|')}|create${'Write'}Stream|rename|unlink|mkdir|rm|rmdir)\\b`);
  assert.doesNotMatch(source, forbidden);
});

test('16. runtime source has no subprocess execution', async () => {
  const source = (await Promise.all(runtimeFiles.map(file => readFile(join(projectRoot, file), 'utf8')))).join('\n');
  assert.doesNotMatch(source, new RegExp(`${'child'}_${'process'}|execFile|spawnSync|spawn\\s*\\(`));
});

test('17. model read leaves all three source files unchanged', async () => {
  const root = await fixtureRoot();
  await putRuntime(root);
  const files = ['current-run.json', 'health.json', 'watermarks.json'].map(name => join(root, name));
  const before = await Promise.all(files.map(fingerprint));
  await buildDashboard(root, { now: NOW });
  assert.deepEqual(await Promise.all(files.map(fingerprint)), before);
});

test('18. repeated API polling leaves source files unchanged', async () => {
  const root = await fixtureRoot();
  await putRuntime(root);
  const file = join(root, 'health.json');
  const before = await fingerprint(file);
  await withServer(root, async base => {
    assert.equal((await fetch(`${base}/api/dashboard`)).status, 200);
    assert.equal((await fetch(`${base}/api/dashboard`)).status, 200);
    const head = await fetch(`${base}/api/dashboard`, { method: 'HEAD' });
    assert.equal(head.status, 200);
    assert.equal(await head.text(), '');
    assert.equal(head.headers.get('cache-control'), 'no-store');
    assert.match(head.headers.get('content-security-policy'), /default-src 'none'/);
  });
  assert.deepEqual(await fingerprint(file), before);
});

test('19. page contains no removed evidence or fixed-lane UI', async () => {
  const html = await readFile(join(projectRoot, 'public', 'index.html'), 'utf8');
  assert.doesNotMatch(html, /evidence|checkpoint|forward shadow|12-lane/i);
  assert.match(html, /current-run\.json, health\.json, and watermarks\.json/);
});

test('20. CLI state-root argument overrides the historical default', () => {
  const stateRoot = 'E:\\microstructure\\runtime-state\\f1-storage-v2-production-20260821-r2';
  assert.deepEqual(argumentsFrom(['--port', '2000', '--state-root', stateRoot]), { port: 2000, stateRoot });
});

import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdtempSync, rmSync, readFileSync } from 'node:fs';
import { join } from 'node:path';
import { tmpdir } from 'node:os';
import { spawnSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';
import { projectHostObservation, observerStorage } from '../lib/host-observation.mjs';
import { createStorageObservation } from '../lib/collector-storage.mjs';
import { createCollectorModel } from '../lib/collector-model.mjs';
import { createRunHistory } from '../lib/collector-history.mjs';
import { renderCollector } from '../public/collector-app.js';
import { collectorFixture, writer, NOW } from './split-fixtures.mjs';

const at = new Date(NOW).toISOString();
const config = { hot_root: '/hot', hot_uuid: 'fixture-uuid', hot_fstype: 'ext4' };
const receipt = () => ({ schema_version: 'dashboard-host-observation-v1', authority: 'READ_ONLY_HOST_OBSERVATION', at,
  cpu: { at, usage_percent: 18.5, package_c: 64, package_power_w: 12.5, thermal_active: false, new_throttling: false },
  memory: { total_bytes: 10000, available_bytes: 4000 }, ac_online: true,
  network: [{ name: 'eth0', kind: 'Ethernet', state: 'up' }], clock: { state: 'SYNCED', offset_seconds: -0.0002 },
  heartbeat_reporter: { state: 'ACTIVE', restarts: 0 },
  storage: { state: 'AVAILABLE', mount: '/hot', uuid: 'fixture-uuid', fstype: 'ext4', observed_at: at,
    total_bytes: 1000, used_bytes: 200, available_bytes: 700, reserved_bytes: 100 },
  footprints: { factual: { state: 'AVAILABLE', allocated_bytes: 123, at }, staging: { state: 'AVAILABLE', allocated_bytes: 0, at } } });

test('host values require a valid, fresh observer and separately fresh guard sample', () => {
  const r = receipt(); r.serial = 'must not leak'; r.cpu.usage_percent = 101;
  let h = projectHostObservation(r, NOW);
  assert.equal(h.cpu.usage_percent, null); assert.equal(h.cpu.package_c, 64); assert.equal(h.memory.used_bytes, 6000);
  assert.equal(h.heartbeat_reporter.state, 'ACTIVE'); assert.equal(h.serial, undefined);
  r.cpu.at = new Date(NOW - 46000).toISOString(); h = projectHostObservation(r, NOW);
  assert.equal(h.cpu.package_c, null); assert.equal(h.clock.state, 'SYNCED');
  h = projectHostObservation(r, NOW + 91000);
  assert.equal(h.memory, null); assert.equal(h.ac_online, null); assert.equal(h.clock.state, 'UNKNOWN');
  r.schema_version = 'other'; assert.equal(projectHostObservation(r, NOW).heartbeat_reporter.state, 'UNKNOWN');
});

test('observer capacity cannot bypass configured identity, freshness or capacity reconciliation', () => {
  let r = receipt(); let s = observerStorage(config, r, NOW);
  assert.equal(s.available_bytes, 700); assert.equal(s.reserved_bytes, 100); assert.equal(s.footprints.staging.allocated_bytes, 0);
  assert.equal(s.growth_24h_bytes, null);
  assert.throws(() => observerStorage({ ...config, hot_uuid: 'wrong' }, r, NOW), /IDENTITY_MISMATCH/);
  assert.throws(() => observerStorage(config, r, NOW + 91000), /STALE/);
  r.storage.used_bytes = 201; assert.throws(() => observerStorage(config, r, NOW), /INVALID_CAPACITY/);
  r = receipt(); r.storage.growth_24h_bytes = -15; r.storage.growth_interval_ms = 86400000;
  assert.equal(observerStorage(config, r, NOW).growth_24h_bytes, -15);
  r.storage.growth_interval_ms = 4000; assert.equal(observerStorage(config, r, NOW).growth_24h_bytes, null);
});

test('restricted dashboard reads verified capacity without opening host devices', () => {
  const storage = createStorageObservation(() => { throw Error('must not probe devices'); });
  const host = { at, mount: { uuid: config.hot_uuid, fstype: config.hot_fstype }, devices: [{ name: 'lexar', temperature_c: 39 }] };
  let s = storage(config, host, NOW, receipt());
  assert.equal(s.state, 'AVAILABLE'); assert.equal(s.temperature_c, 39); assert.equal(s.factual_root_usage, 123);
  s = storage(config, host, NOW + 91000, receipt());
  assert.equal(s.state, 'UNKNOWN'); assert.equal(s.available_bytes, null); assert.equal(s.factual_root_usage, null);
});

test('model wires configured host/storage/history and UI separates local reporter from remote delivery', t => {
  const root = mkdtempSync(join(tmpdir(), 'host-wiring-'));
  t.after(() => rmSync(root, { recursive: true, force: true }));
  const runRoot = join(root, 'current', 'run'), fixture = collectorFixture(runRoot), write = writer(root);
  write('host/host.json', receipt()); write('storage.json', config);
  const options = { runRoot, publicationRoot: fixture.publicationRoot, hostObservationRoot: join(root, 'host'), storageConfig: join(root, 'storage.json'), now: () => NOW };
  const m = createCollectorModel(options).build(), html = renderCollector(m, { view: 'host' });
  assert.equal(m.storage.state, 'AVAILABLE'); assert.equal(m.clock.current_state, 'SYNCED'); assert.equal(m.health.clock_state, 'SYNCED');
  assert.match(html, /64\.0 °C/); assert.match(html, /18\.5%/); assert.match(html, /12\.5 W/);
  assert.match(html, /Local heartbeat reporter<\/dt><dd>ACTIVE/); assert.match(html, /Remote status reader not connected/);
  assert.match(html, /Collecting 24-hour baseline/);
  const disconnected = renderCollector(m, { view: 'host', disconnected: true });
  assert.doesNotMatch(disconnected, /64\.0 °C|18\.5%|12\.5 W|<dd>ACTIVE/);
});

test('explicit history roots retain old failed runs outside current campaign without modifying receipts', t => {
  const root = mkdtempSync(join(tmpdir(), 'history-roots-'));
  t.after(() => rmSync(root, { recursive: true, force: true }));
  const first = join(root, 'legacy', 'old'), second = join(root, 'campaign', 'new');
  for (const [path, id, result] of [[first, 'old-failure', 'FAIL'], [second, 'new-pass', 'PASS']]) {
    const f = collectorFixture(path); const write = writer(path);
    write('run-contract.json', { ...f.contract, run_id: id });
    write('combined-report.json', { run_id: id, end: at, result, readiness_result: result });
  }
  const before = readFileSync(join(first, 'combined-report.json'));
  const h = createRunHistory()([join(root, 'legacy'), join(root, 'campaign'), join(root, 'legacy')], NOW);
  assert.equal(h.state, 'AVAILABLE'); assert.equal(h.runs.length, 2);
  assert.ok(h.runs.find(r => r.run_id === 'old-failure').findings.some(f => f.code === 'READINESS_FAILED'));
  assert.deepEqual(readFileSync(join(first, 'combined-report.json')), before);
});

test('Python observer bounded tails, persistent baselines, clock fallback and bounded allocation sampling', () => {
  const result = spawnSync(process.platform === 'win32' ? 'python' : 'python3', ['-B', fileURLToPath(new URL('./host-observer-checks.py', import.meta.url))], { encoding: 'utf8', timeout: 15000 });
  assert.equal(result.status, 0, result.stderr || result.stdout);
});

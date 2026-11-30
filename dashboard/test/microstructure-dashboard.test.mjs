import assert from 'node:assert/strict';
import { mkdtempSync, writeFileSync, appendFileSync, renameSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join, resolve, dirname, basename } from 'node:path';
import { test } from 'node:test';
import { createMicrostructureModel } from '../lib/microstructure-model.mjs';
import { createArtifactReader, TAIL_BYTES } from '../lib/microstructure-readers.mjs';
import { createMicrostructureServer, argumentsFrom } from '../microstructure-server.mjs';
import { renderDashboard } from '../public/microstructure-app.js';
import { writeFixture, NOW } from './microstructure-fixtures.mjs';

function fixture(t, scenario) {
  const root = mkdtempSync(join(tmpdir(), 'microstructure-dashboard-'));
  t.after(() => { assert.equal(dirname(resolve(root)), resolve(tmpdir())); assert.ok(basename(root).startsWith('microstructure-dashboard-')); rmSync(root, { recursive: true, force: true }); });
  return { root, ...writeFixture(root, scenario) };
}

test('FINALIZING keeps stopped L2 lanes valid and exposes maintenance deferral', t => {
  const { root, status, index, write } = fixture(t);
  Object.assign(status, { capture_state: 'CAPTURE_COMPLETE', capture_result: 'PASS', maintenance_state: 'FINALIZING', compaction_active: true, compaction_health: 'DEGRADED',
    active_index: { ...index, observed_at: new Date(NOW - 240000).toISOString(), freshness: 'DEFERRED_BY_MAINTENANCE' } });
  status.lanes.forEach(lane => { lane.last_event = NOW - 240000; });
  write('l2/status.json', status);
  const model = createMicrostructureModel({ runRoot: root, now: () => NOW }).build();
  assert.equal(model.run.status, 'FINALIZING');
  assert.equal(model.compaction.finalizer_state, 'FINALIZING');
  assert.ok(model.l2_lanes.every(lane => !lane.stale));
  assert.equal(model.active_index.lifecycle, 'DEFERRED_BY_MAINTENANCE');
  assert.equal(model.active_index.age_ms, 240000);
  assert.equal(model.active_index.stale, false);
  assert.match(renderDashboard(model), /FINALIZING/);
  assert.match(renderDashboard(model), /DEFERRED_BY_MAINTENANCE/);
  status.compaction_health = 'FAILED';
  write('l2/status.json', status);
  const failed = createMicrostructureModel({ runRoot: root, now: () => NOW }).build();
  assert.equal(failed.active_index.freshness, 'FAILED');
  assert.equal(failed.active_index.stale, true);
  status.active_index.freshness = 'STALE_WHILE_IDLE';
  write('l2/status.json', status);
  const idle = createMicrostructureModel({ runRoot: root, now: () => NOW }).build();
  assert.equal(idle.active_index.lifecycle, 'STALE_WHILE_IDLE');
  assert.match(renderDashboard(idle), /STALE_WHILE_IDLE/);
  write('combined-report.json', { end: new Date(NOW).toISOString(), result: 'FAIL', capture_result: 'PASS', maintenance_result: 'PASS', readiness_result: 'FAIL', l2: { observability_result: 'FAIL' } });
  const final = createMicrostructureModel({ runRoot: root, now: () => NOW }).build();
  assert.equal(final.run.capture_result, 'PASS');
  assert.equal(final.run.observability_result, 'FAIL');
  assert.ok(final.alerts.some(row => row.code === 'OBSERVABILITY_FAILED'));
});

test('combined normalization aggregate survives projection without labeling captured facts as lost', t => {
  const { root, status, telemetry, write } = fixture(t);
  for (const [total, blocker] of [[0, null], [1, 'SOURCE_NORMALIZATION_REJECTIONS'], [null, 'INVALID_NORMALIZATION_COUNTERS']]) {
    write('combined-report.json', { end: new Date(NOW).toISOString(), result: blocker ? 'FAIL' : 'PASS', capture_result: 'PASS', readiness_result: blocker ? 'FAIL' : 'PASS', readiness_blockers: blocker ? [blocker] : [], l2: { ...status, normalization_rejections: 0 }, trades: { ...telemetry.trades, normalization_rejections: total } });
    const model = createMicrostructureModel({ runRoot: root, now: () => NOW }).build();
    assert.deepEqual(model.normalization, { l2_rejections: 0, trade_rejections: total });
    assert.equal(model.run.capture_result, 'PASS');
    assert.equal(model.run.readiness_result, blocker ? 'FAIL' : 'PASS');
    if (blocker) assert.ok(model.alerts.some(row => row.code === blocker));
    else assert.ok(!model.alerts.some(row => row.code === 'SOURCE_NORMALIZATION_REJECTIONS'));
    assert.ok(!model.alerts.some(row => row.code === 'CAPTURE_FAILED'));
  }
});

test('RUNNING producer status exposes six live lanes and honest index freshness without a sidecar', t => {
  const { root, status, index, write } = fixture(t);
  rmSync(join(root, 'active-index-status.json'));
  status.lanes.forEach(lane => { lane.trust_state = 'LIVE'; delete lane.final_trust_state; });
  status.active_index = { ...index, lifecycle: 'IDLE', observed_at: new Date(NOW).toISOString() };
  write('l2/status.json', status);
  const model = createMicrostructureModel({ runRoot: root, now: () => NOW }).build();
  assert.equal(model.run.status, 'RUNNING');
  for (const lane of model.l2_lanes) {
    assert.equal(lane.state, 'LIVE');
    for (const key of ['p50', 'p95', 'p99', 'p99_9', 'max']) assert.ok(lane.latency[key] > 0);
  }
  assert.equal(model.active_index.health, 'HEALTHY'); assert.equal(model.active_index.mode, 'WARM_INCREMENTAL');
  assert.equal(model.active_index.active_parts, index.active_part_count); assert.equal(model.active_index.lifecycle, 'IDLE');
  status.active_index.observed_at = new Date(NOW - 180000).toISOString();
  status.active_index.lifecycle = 'SKIPPED_BUSY'; status.active_index.skipped_busy = 3;
  write('l2/status.json', status);
  const stale = createMicrostructureModel({ runRoot: root, now: () => NOW }).build();
  assert.equal(stale.active_index.stale, true); assert.equal(stale.active_index.skipped_busy, 3);
  assert.ok(stale.alerts.some(row => row.code === 'INDEX_STALE'));
  status.active_index.health = 'DEGRADED'; status.active_index.lifecycle = 'DEGRADED'; status.active_index.last_error = 'observation failed';
  write('l2/status.json', status);
  const failed = createMicrostructureModel({ runRoot: root, now: () => NOW }).build();
  assert.equal(failed.active_index.last_error, 'observation failed');
  assert.ok(failed.alerts.some(row => row.code === 'INDEX_DEGRADED'));
});

for (const [scenario, expected] of [['healthy', null], ['reconnect', 'RECONNECT_ACTIVE'], ['trade-stale', 'TRADE_STALE'], ['spool-backlog', 'SPOOL_BACKLOG'], ['compactor-active', null], ['index-degraded', 'INDEX_DEGRADED'], ['index-rebuilding', 'INDEX_REBUILDING'], ['completed', 'RUN_COMPLETE'], ['failed', 'CAPTURE_FAILED'], ['missing-source', 'SOURCE_UNAVAILABLE_OR_STALE'], ['partial-line', null]]) {
  test(`microstructure fixture: ${scenario}`, t => {
    const { root } = fixture(t, scenario);
    const model = createMicrostructureModel({ runRoot: root, now: () => NOW }).build();
    assert.equal(model.l2_lanes.length, 6); assert.equal(model.trade_lanes.length, 6);
    assert.equal(model.active_index.authority, 'DERIVED / REBUILDABLE');
    if (expected) assert.ok(model.alerts.some(item => item.code === expected));
    if (scenario === 'healthy') assert.ok(model.alerts.every(item => item.severity === 'INFO'));
    if (scenario === 'compactor-active') assert.equal(model.compaction.state, 'ACTIVE');
    if (scenario === 'completed') { assert.equal(model.run.status, 'COMPLETED'); assert.equal(model.run.remaining_ms, 0); }
    if (scenario === 'index-rebuilding') assert.equal(model.active_index.mode, 'COLD_REBUILD');
    if (scenario === 'partial-line') assert.equal(model.trade_lanes[0].captured, 50);
    const html = renderDashboard(model);
    assert.equal((html.match(/data-lane=/g) ?? []).length, 12);
    assert.match(html, /Active-part index/); assert.match(html, /DERIVED \/ REBUILDABLE/);
    assert.match(html, /not proof of data loss/);
  });
}

test('bounded tail tolerates invalid/partial lines, truncation and replacement without FD leaks', t => {
  const { root } = fixture(t);
  const path = join(root, 'tail.jsonl'), reader = createArtifactReader();
  writeFileSync(path, `${'x'.repeat(TAIL_BYTES * 3)}\n{"n":1}\ninvalid\n{"n":`);
  assert.equal(reader.read(root, 'tail.jsonl', { tail: true }).data.n, 1);
  assert.equal(reader.metrics.bytes_read, TAIL_BYTES);
  const before = reader.metrics.bytes_read;
  reader.read(root, 'tail.jsonl', { tail: true }); assert.equal(reader.metrics.bytes_read, before);
  writeFileSync(path, '{"n":2}\n'); assert.equal(reader.read(root, 'tail.jsonl', { tail: true }).data.n, 2);
  writeFileSync(join(root, 'replacement'), '{"n":3}\n'); renameSync(join(root, 'replacement'), path);
  assert.equal(reader.read(root, 'tail.jsonl', { tail: true }).data.n, 3);
  writeFileSync(path, '{"n":4}'); assert.equal(reader.read(root, 'tail.jsonl', { tail: true }).available, false);
  assert.equal(reader.read(root, '../outside.json').available, false);
  assert.equal(reader.metrics.opens, reader.metrics.closes);
});

test('stale sources, bounded report cache, escaping, and replay failure', t => {
  const { root, status, telemetry, write } = fixture(t);
  status.replay_result = 'FAIL'; write('l2/status.json', status);
  write('run-contract.json', { run_id: '<img src=x onerror=alert(1)>', start: new Date(NOW - 100000).toISOString(), requested_duration: 1000000 });
  const reader = createMicrostructureModel({ runRoot: root, now: () => NOW + 120000 });
  let model = reader.build(); assert.equal(model.run.status, 'STALE');
  assert.ok(model.alerts.some(item => item.code === 'REPLAY_FAILED'));
  assert.ok(!renderDashboard(model).includes('<img src=x'));
  write('combined-report.json', { end: new Date(NOW).toISOString(), result: 'PASS', l2: { ...status, compaction: { input_manifest: { sources: 'x'.repeat(1024 * 1024) } } }, trades: telemetry.trades });
  model = reader.build(); const bytes = reader.metrics.bytes_read;
  for (let i = 0; i < 20; i++) reader.build();
  assert.equal(reader.metrics.bytes_read, bytes); assert.equal(reader.metrics.opens, reader.metrics.closes);
  assert.ok(JSON.stringify(model).length < 50000);
});

test('GET/HEAD only, production assets, API, traversal rejection and CLI validation', async t => {
  const { root } = fixture(t);
  const server = createMicrostructureServer({ runRoot: root, now: () => NOW });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  try {
    const url = `http://127.0.0.1:${server.address().port}`;
    const response = await fetch(`${url}/api/dashboard`);
    assert.equal(response.status, 200); assert.equal((await response.json()).l2_lanes.length, 6);
    assert.match(await (await fetch(url)).text(), /MICROSTRUCTURE DISCOVERY FACTORY/);
    for (const path of ['/', '/api/dashboard', '/app.js', '/styles.css', '/microstructure.css']) {
      const head = await fetch(url + path, { method: 'HEAD' }); assert.equal(head.status, 200); assert.equal(await head.text(), '');
    }
    for (const method of ['POST', 'PUT', 'DELETE', 'PATCH', 'OPTIONS']) assert.equal((await fetch(url, { method })).status, 405);
    for (const path of ['/%2e%2e%2fpackage.json', '/%5c..%5cpackage.json', '/%00', '/%ZZ']) assert.equal((await fetch(url + path)).status, 400);
    assert.equal((await fetch(url + '/package.json')).status, 404);
    assert.match(response.headers.get('content-security-policy'), /default-src 'none'/);
  } finally { await new Promise(resolve => server.close(resolve)); }
  assert.equal(argumentsFrom([]).port, 8787);
  assert.throws(() => argumentsFrom(['--port', '0'])); assert.throws(() => argumentsFrom(['--run-root']));
});

test('tail advances on append and newest run discovery remains shallow', t => {
  const { root } = fixture(t);
  const nested = join(root, 'microstructure-combined', 'run'); writeFixture(nested);
  const builder = createMicrostructureModel({ stateRoot: root, now: () => NOW });
  assert.equal(builder.build().run.run_id, 'fixture-healthy');
  appendFileSync(join(nested, 'telemetry.jsonl'), `${JSON.stringify({ at: new Date(NOW).toISOString(), trades: { lanes: {} } })}\n`);
  assert.equal(builder.build().trade_lanes[0].captured, null);
});


test('authoritative live L2 abort overrides running trades and exposes shared venue counters', t => {
  const { root, status, write } = fixture(t);
  status.capture_state = 'CAPTURE_ABORTED'; status.capture_result = 'FAIL';
  status.capture_error = 'source_continuity_failed'; status.capture_failed_at = new Date(NOW).toISOString();
  status.transport = { bybit: { transport_interruptions: 1, reconnect_attempts: 2, successful_reconnects: 0, failed_recovery_episodes: 1 } };
  write('l2/status.json', status);
  const model = createMicrostructureModel({ runRoot: root, now: () => NOW }).build();
  assert.equal(model.run.status, 'CAPTURE_FAILED_TRADES_RUNNING');
  assert.equal(model.run.capture_result, 'FAIL');
  assert.equal(model.run.capture_error, 'source_continuity_failed');
  for (const lane of model.l2_lanes.filter(lane => lane.venue === 'bybit')) {
    assert.equal(lane.reconnects, 2); assert.match(lane.transport_scope, /shared/);
  }
  assert.ok(model.trade_lanes.every(lane => lane.state === 'OBSERVED'));
});

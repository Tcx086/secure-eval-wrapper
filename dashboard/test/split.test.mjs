import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdtempSync, rmSync, writeFileSync, mkdirSync, symlinkSync, readFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join, dirname, resolve } from 'node:path';
import { createHash } from 'node:crypto';
import { get } from 'node:http';
import { createArtifactReader } from '../lib/microstructure-readers.mjs';
import { createCollectorModel } from '../lib/collector-model.mjs';
import { createResearchModel } from '../lib/research-model.mjs';
import { createCollectorServer, collectorArguments } from '../collector-server.mjs';
import { createResearchServer, researchArguments } from '../research-server.mjs';
import { freshness } from '../lib/display.mjs';
import { renderDiagnostics as renderCollector } from '../public/collector-app.js';
import { renderResearch } from '../public/research-app.js';
import { collectorFixture, researchFixture, writer, NOW } from './split-fixtures.mjs';

function temporary(t) {
  const root = mkdtempSync(join(tmpdir(), 'dashboard-split-'));
  t.after(() => { assert.equal(dirname(resolve(root)), resolve(tmpdir())); rmSync(root, { recursive: true, force: true }); });
  return root;
}
test('Collector scenarios preserve unknown, stale-data/online, certification debt, and no false offline claims', t => {
  const root = temporary(t);
  for (const [scenario, state] of [['healthy', 'HEALTHY'], ['source-degraded', 'DEGRADED'], ['certification-debt', 'DEGRADED'], ['stale-publication', 'DEGRADED'], ['unknown', 'STALE']]) {
    const runRoot = join(root, scenario), { publicationRoot } = collectorFixture(runRoot, scenario);
    const model = createCollectorModel({ runRoot, publicationRoot, now: () => NOW }).build();
    assert.equal(model.overall_state, state, scenario);
    assert.equal(model.health.schema_version, 'collector-health-v1');
    assert.equal(model.health.last_certified_time, null); // Worker progress is not certification completion.
    assert.equal(model.health.last_market_available_time, null); // received != available time.
    assert.equal(model.clock.current_state, 'UNKNOWN');
    assert.equal(model.event_feed.history_state, 'UNSUPPORTED');
    assert.doesNotMatch(JSON.stringify(model.health), /HOST_OR_NETWORK_OFFLINE|password|command|deployment/);
    assert.match(renderCollector(model), /CERTIFICATION|Certification/);
  }
  const empty = createCollectorModel({ runRoot: join(root, 'absent'), now: () => NOW }).build();
  assert.equal(empty.overall_state, 'UNKNOWN'); assert.equal(empty.service_state, 'UNKNOWN');
  const stale = join(root, 'data-stale'), f = collectorFixture(stale);
  f.status.lanes[0].source_coverage.last_received_frame_time = NOW - 120000; f.write('l2/status.json', f.status);
  const model = createCollectorModel({ runRoot: stale, now: () => NOW }).build();
  assert.equal(model.service_state, 'ONLINE'); assert.equal(model.data_state, 'STALE');
  assert.equal(model.overall_state, 'STALE');
});
test('Reader caps, full ledger completeness, containment, versions, freshness and future clock', t => {
  const root = temporary(t), reader = createArtifactReader(), write = writer(root);
  write('good.json', { ok: true });
  assert.equal(reader.read(root, '../secret.json').available, false);
  assert.equal(reader.read(root, 'good.json', { limit: 2 }).available, false);
  writeFileSync(join(root, 'ledger.jsonl'), '{"ok":1}\n{"partial":');
  assert.equal(reader.read(root, 'ledger.jsonl', { records: 3 }).error, 'INCOMPLETE_JOURNAL');
  writeFileSync(join(root, 'ledger.jsonl'), '{}\n{}\n');
  assert.equal(reader.read(root, 'ledger.jsonl', { records: 1 }).error, 'RECORD_LIMIT');
  assert.equal(freshness(null, NOW).state, 'UNKNOWN');
  assert.equal(freshness(NOW - 400000, NOW).state, 'STALE');
  assert.equal(freshness(NOW + 60000, NOW).state, 'CLOCK_SKEW');
  write('dashboard-index.json', { schema_version: 2, entries: [] });
  assert.equal(createResearchModel({ researchRoot: root }).build().index_state, 'INVALID');
});
test('Certification completion uses completed state, with unresolved reasons and separate transition clock', t => {
  const root = temporary(t); collectorFixture(root);
  const write = writer(root), completedAt = new Date(NOW - 60000).toISOString();
  write(`certification-worker/states/${'c'.repeat(64)}.json`, { schema_version: 'v2-certification-state-v1', id: 'done', state: 'COMPLETED', updated_at: completedAt,
    job: { identity: { start_ms: NOW - 3600000, end_ms: NOW - 60000 } } });
  write(`certification-worker/states/${'d'.repeat(64)}.json`, { schema_version: 'v2-certification-state-v1', id: 'blocked', state: 'BLOCKED_PREDECESSOR', updated_at: new Date(NOW).toISOString(),
    reason: 'PREDECESSOR_FAILED', job: { identity: { start_ms: NOW - 60000, end_ms: NOW } } });
  const model = createCollectorModel({ runRoot: root, now: () => NOW }).build();
  assert.equal(model.health.last_certified_time, completedAt);
  assert.equal(model.certification.unresolved[0].reason, 'PREDECESSOR_FAILED');
  assert.equal(model.certification.latest_certified_interval.end_ms, NOW - 60000);
  assert.notEqual(model.freshness.certification.timestamp, model.freshness.certification_completion.timestamp);
});
test('Collector ignores unrelated lifecycle and file mtime as liveness; legacy completion is stopped', t => {
  const root = temporary(t), run = join(root, 'run'), lifecycleRoot = join(root, 'lifecycle');
  const f = collectorFixture(run), write = writer(lifecycleRoot);
  write('dispatch.json', { run_id: 'other-run' }); write('lifecycle.json', { status: 'FAIL' }); write('owner.json', { pid: 42 });
  let model = createCollectorModel({ runRoot: run, lifecycleRoot, now: () => NOW }).build();
  assert.equal(model.service_state, 'ONLINE'); assert.equal(model.machine.owner_pid, null);
  f.write('combined-report.json', { end: new Date(NOW).toISOString(), result: 'PASS' });
  model = createCollectorModel({ runRoot: run, now: () => NOW }).build();
  assert.equal(model.service_state, 'STOPPED');
  rmSync(join(run, 'combined-report.json'));
  delete f.status.updated_at; f.write('l2/status.json', f.status);
  writeFileSync(join(run, 'telemetry.jsonl'), '{}\n');
  model = createCollectorModel({ runRoot: run, now: () => NOW }).build();
  assert.equal(model.service_state, 'UNKNOWN'); assert.equal(model.freshness.collector_process.timestamp, null);
});
test('Research native selection, failed trials, ancestry, ecology and Shadow ceiling render', t => {
  const root = temporary(t); researchFixture(root);
  const builder = createResearchModel({ researchRoot: root, now: () => NOW }), model = builder.build();
  assert.deepEqual(model.issues, []); assert.equal(model.candidates.length, 5);
  assert.ok(model.trials.some(r => r.status === 'INVALID')); assert.ok(model.trials.some(r => r.status === 'ABORTED'));
  assert.equal(model.trial_counts.REGISTERED, 1);
  assert.equal(model.candidates[0].sections.selection.evidence.dsr.probability, 0.87);
  assert.equal(model.candidates[1].sections.selection.state, 'NOT_APPLICABLE');
  assert.equal(model.candidates[1].sections.selection.evidence.dsr.probability, null);
  assert.equal(model.candidates[4].sections.shadow.state, 'SHADOW_PASSED');
  assert.equal(model.candidates[4].live_ready, false);
  assert.equal(model.candidates[4].sections.distinctness.evidence.summary.scopes.NORMAL.classification, 'DISTINCT');
  assert.equal(model.candidates[4].sections.economics.evidence.summary.execution_fidelity, 'L1_RESEARCH');
  assert.match(model.candidates[4].sections.portfolio.evidence.authority, /not orders/);
  const html = model.candidates.map(c => renderResearch(model, c.id)).join('');
  for (const text of ['SCREEN', 'SWEEP', 'CONTINUATION', 'SIMULATED', 'UNOBSERVABLE', 'FlowGamma', 'NOT_APPLICABLE', 'SHADOW_PASSED is not LIVE READY', 'INVALID']) assert.ok(html.includes(text), text);
  assert.doesNotMatch(JSON.stringify(model), /spool|staging|owner_pid/);
  assert.ok(Buffer.byteLength(JSON.stringify(model)) < 100000);
  assert.ok(builder.build().cache_age_ms === 0);
});
test('Research refuses traversal, symlink roots, cross-candidate evidence and unsupported schema', t => {
  const root = temporary(t), outside = temporary(t), write = writer(root);
  researchFixture(outside);
  mkdirSync(join(root, 'safe'));
  symlinkSync(outside, join(root, 'escape'), process.platform === 'win32' ? 'junction' : 'dir');
  for (const path of ['../outside', 'escape']) {
    write('dashboard-index.json', { schema_version: 'research-dashboard-index-v1', entries: [{ kind: 'dataset', id: 'x', path }] });
    const result = createResearchModel({ researchRoot: root }).build();
    assert.equal(result.datasets.length, 0); assert.equal(result.issues.length, 1);
  }
  const f = researchFixture(root);
  const index = f.entries.find(e => e.id === 'candidate-v2:measured');
  index.artifacts.selection = 'candidates/not-applicable/selection';
  f.write('dashboard-index.json', { schema_version: 'research-dashboard-index-v1', entries: f.entries });
  assert.equal(createResearchModel({ researchRoot: root }).build().candidates[0].sections.selection.error, 'CANDIDATE_BINDING_MISMATCH');
  index.artifacts.selection = 'candidates/measured/selection';
  f.write('dashboard-index.json', { schema_version: 'research-dashboard-index-v1', entries: f.entries });
  f.write('candidates/measured/selection/selection-evidence.json', { schema_version: 99, evidence_id: 'selection-robustness-evidence:x', payload: {} });
  assert.equal(createResearchModel({ researchRoot: root }).build().candidates[0].sections.selection.state, 'INVALID');
  f.write('candidates/shadow-passed/shadow/decision/shadow-verdict.json', { schema_version: 1, payload: { status: 'SHADOW_PASSED', live_ready: true } });
  assert.equal(createResearchModel({ researchRoot: root }).build().candidates[4].sections.shadow.error, 'MEMBER_DIGEST_MISMATCH');
});
test('Native NOT_COMPUTABLE and partial selection scope are not schema failures', t => {
  const root = temporary(t), f = researchFixture(root), name = 'candidates/measured/selection/selection-evidence.json';
  const evidence = JSON.parse(readFileSync(join(root, name)));
  evidence.payload.dsr = { status: 'NOT_COMPUTABLE', reason: 'zero variance', probability: null };
  f.write(name, evidence);
  assert.equal(createResearchModel({ researchRoot: root }).build().candidates[0].sections.selection.state, 'NOT_COMPUTABLE');
  evidence.payload.applicability.scope_status = 'PARTIAL_SELECTION_SCOPE'; f.write(name, evidence);
  assert.equal(createResearchModel({ researchRoot: root }).build().candidates[0].sections.selection.state, 'PARTIAL_SELECTION_SCOPE');
});
test('Indexed Shadow registration takes native lifecycle from retained TrialLedger without live promotion', t => {
  const root = temporary(t), f = researchFixture(root), candidate = f.entries.find(e => e.id === 'candidate-v2:measured');
  candidate.artifacts.shadow = 'registered-shadow';
  f.write('registered-shadow/registration.json', { spec: { schema_version: 1 }, session_id: 'shadow:registered', trial_id: 'trial:1', audit_time: new Date(NOW).toISOString() });
  f.write('dashboard-index.json', { schema_version: 'research-dashboard-index-v1', entries: f.entries });
  const model = createResearchModel({ researchRoot: root }).build();
  assert.equal(model.candidates[0].sections.shadow.state, 'INVALID');
  assert.equal(model.candidates[0].sections.shadow.evidence.current_lifecycle, 'INVALID');
  assert.equal(model.candidates[0].sections.shadow.evidence.live_ready, false);
});
test('Independent HTTP surfaces GET/HEAD only, allowlisted assets, no filesystem or cross-domain APIs', async t => {
  const root = temporary(t); collectorFixture(join(root, 'collector')); researchFixture(join(root, 'research'));
  const immutable = join(root, 'research/dashboard-index.json'), before = createHash('sha256').update(readFileSync(immutable)).digest('hex');
  for (const [factory, options, api, forbidden] of [
    [createCollectorServer, { runRoot: join(root, 'collector'), now: () => NOW }, '/api/collector', '/api/research'],
    [createResearchServer, { researchRoot: join(root, 'research'), now: () => NOW }, '/api/research', '/api/collector'],
  ]) {
    const server = factory(options); await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
    try {
      const url = `http://127.0.0.1:${server.address().port}`;
      for (const path of ['/', '/app.js', '/ui.js', '/styles.css', '/microstructure.css', api]) {
        assert.equal((await fetch(url + path)).status, 200);
        const head = await fetch(url + path, { method: 'HEAD' }); assert.equal(head.status, 200); assert.equal(await head.text(), '');
      }
      for (const method of ['POST', 'PUT', 'PATCH', 'DELETE', 'OPTIONS']) assert.equal((await fetch(url + api, { method })).status, 405);
      assert.equal((await fetch(url + forbidden)).status, 404);
      assert.equal((await fetch(url + '/%2e%2e%2fsecret')).status, 400);
      assert.equal((await fetch(url + '/file?path=C:/Windows')).status, 404);
      const hostile = await new Promise((resolve, reject) => get(url, { headers: { Host: 'attacker.invalid' } }, response => { response.resume(); resolve(response.statusCode); }).on('error', reject));
      assert.equal(hostile, 403);
      if (api.includes('collector')) assert.equal((await (await fetch(url + '/api/collector/health')).json()).schema_version, 'collector-health-v1');
      else assert.equal((await fetch(url + '/api/research/candidates/' + encodeURIComponent('candidate-v2:measured'))).status, 200);
    } finally { await new Promise(resolve => server.close(resolve)); }
  }
  assert.equal(createHash('sha256').update(readFileSync(immutable)).digest('hex'), before);
  assert.equal(collectorArguments([]).port, 8787); assert.equal(researchArguments([]).port, 8788);
  assert.throws(() => collectorArguments(['--run-root'])); assert.throws(() => researchArguments(['--port', '0']));
});

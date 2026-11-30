import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdtempSync, rmSync, readFileSync, readdirSync, symlinkSync, mkdirSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { createHash } from 'node:crypto';
import { projectHourlyCertification } from '../lib/hourly-certification.mjs';
import { createCollectorModel } from '../lib/collector-model.mjs';
import { renderCollector } from '../public/collector-app.js';
import { hourlyFixture, START, NOW, HOUR } from './hourly-fixtures.mjs';
const setup = t => { const root = mkdtempSync(join(tmpdir(), 'hourly-ui-')); t.after(() => rmSync(root, { recursive: true, force: true })); return root; };
const digest = file => createHash('sha256').update(readFileSync(file)).digest('hex');

test('campaign stays PENDING while full hours PASS and partial boundary failures remain unchanged', t => {
  const root = setup(t), f = hourlyFixture(root), state = join(root, `certification-worker/states/${f.entries[0].id}.json`), before = digest(state);
  const m = createCollectorModel({ runRoot: root, now: () => NOW }).build(), h = m.certification.hourly;
  assert.equal(h.state, 'AVAILABLE'); assert.equal(h.full_hours.passed, 1); assert.equal(h.full_hours.failed, 0);
  assert.equal(h.boundary_hours.uncertified_segments, 16); assert.equal(h.hours[0].coverage, 'PARTIAL_BOUNDARY');
  assert.equal(h.hours[0].result, 'UNCERTIFIED'); assert.equal(h.hours[1].result, 'PASS');
  assert.equal(h.hours[2].result, 'IN_PROGRESS'); assert.equal(h.hours[3].result, 'NOT_DUE');
  assert.equal(m.certification.state, 'FAILED'); assert.equal(m.certification.debt, 16); assert.equal(m.overall_state, 'DEGRADED');
  const html = renderCollector(m); assert.match(html, /Campaign result<\/dt><dd>PENDING/);
  for (const text of ['Hourly certification', 'PARTIAL BOUNDARY', '16 / 16', 'PRODUCER_FAILED', 'Native certification worker', 'DEGRADED']) {
    assert.ok(html.includes(text), text);
  }
  assert.equal(digest(state), before); assert.match(renderCollector(m, { disconnected: true }), /UNKNOWN · dashboard disconnected/);
});

test('full-hour failures and missing evidence cannot become PASS through boundary exclusion', t => {
  const f = hourlyFixture(setup(t)); f.entries[16] = { ...f.entries[16], state: 'FAILED', reason: 'EXACT_REPLAY_FAILED', first_failure: 'EXACT_REPLAY_FAILED' };
  let h = projectHourlyCertification(f.contract, f.entries, NOW);
  assert.equal(h.full_hours.failed, 1); assert.equal(h.full_hours.passed, 0); assert.equal(h.hours[1].failed, 1);
  assert.equal(h.hours[1].findings[0].first_failure, 'EXACT_REPLAY_FAILED');
  f.entries.splice(16, 1); h = projectHourlyCertification(f.contract, f.entries, NOW);
  assert.equal(h.hours[1].result, 'UNKNOWN'); assert.equal(h.full_hours.unknown, 1); assert.equal(h.hours[1].unobserved, 1);
  f.entries[0].state = 'FAILED'; f.entries[0].reason = 'DISK_CORRUPTION';
  h = projectHourlyCertification(f.contract, f.entries, NOW); assert.equal(h.boundary_hours.failed_segments, 1);
  assert.match(h.hours[0].findings[0].reason, /DISK_CORRUPTION/); assert.equal(h.hours[0].result, 'FAIL');
});

test('foreign, duplicate and incomplete completion metadata is UNKNOWN, never a partial total', t => {
  const f = hourlyFixture(setup(t));
  for (const entry of [{ ...f.entries[0], job: { identity: { ...f.entries[0].job.identity, run_id: 'foreign' } } }, { ...f.entries[16], certificate_hash: null }])
    assert.equal(projectHourlyCertification(f.contract, [entry], NOW).state, 'UNKNOWN');
  assert.equal(projectHourlyCertification(f.contract, [f.entries[0], f.entries[0]], NOW).state, 'UNKNOWN');
  assert.equal(projectHourlyCertification({ ...f.contract, expected_segments: [...f.contract.expected_segments, f.contract.expected_segments[0]] }, [], NOW).state, 'UNKNOWN');
});

test('all 2704 seven-day identities stay visible beyond the old 512-state limit with a bounded response', t => {
  const root = setup(t), f = hourlyFixture(root, 169); f.entries.length = 0;
  for (let i = 0; i < f.contract.expected_segments.length; i++) f.entries.push({ schema_version: 'v2-certification-state-v1', id: i.toString(16).padStart(64, '0'),
    state: 'COMPLETED', certificate_hash: 'c'.repeat(64), updated_at: new Date(START + 168 * HOUR).toISOString(), job: { identity: f.contract.expected_segments[i] } });
  f.save(); const now = f.contract.end_ms + HOUR;
  const m = createCollectorModel({ runRoot: root, now: () => now }).build(), h = m.certification.hourly;
  assert.equal(h.state, 'AVAILABLE'); assert.equal(h.hours.length, 169); assert.equal(h.full_hours.passed, 167);
  assert.equal(h.boundary_hours.total, 2); assert.equal(h.boundary_hours.passed_segments, 32);
  assert.equal(h.hours.reduce((n, r) => n + r.passed, 0), 2704); assert.ok(Buffer.byteLength(JSON.stringify(m)) < 2 * 1024 * 1024);
});

test('state containment, size and record caps fail visibly without touching evidence', t => {
  const root = setup(t), outside = setup(t), f = hourlyFixture(root); mkdirSync(join(outside, 'states'));
  rmSync(join(root, 'certification-worker/states'), { recursive: true }); symlinkSync(join(outside, 'states'), join(root, 'certification-worker/states'), process.platform === 'win32' ? 'junction' : 'dir');
  const m = createCollectorModel({ runRoot: root, now: () => NOW }).build(); assert.equal(m.certification.hourly.state, 'UNKNOWN');
  assert.match(renderCollector(m), /Missing evidence is not a PASS/); assert.equal(readdirSync(join(outside, 'states')).length, 0);
  const other = setup(t), g = hourlyFixture(other); g.write(`certification-worker/states/${g.entries[0].id}.json`, { padding: 'x'.repeat(16384) });
  assert.equal(createCollectorModel({ runRoot: other, now: () => NOW }).build().certification.hourly.state, 'UNKNOWN');
});

test('a native final failure outranks PENDING and failure text is escaped', t => {
  const root = setup(t), f = hourlyFixture(root); f.entries[0].reason = '<img src=x onerror=alert(1)>'; f.save();
  f.contract.contract_hash = 'a'.repeat(64); f.save();
  f.write('v2-acquisition-terminal.json', { schema_version: 'v2-acquisition-terminal-v1', run_id: f.contract.run_id, contract_hash: f.contract.contract_hash, result: 'FAIL', failures: ['NATIVE_FAILURE'] });
  const m = createCollectorModel({ runRoot: root, now: () => NOW }).build(), html = renderCollector(m);
  assert.match(html, /Campaign result<\/dt><dd>FAIL/); assert.ok(!html.includes('<img src=x'));
  assert.match(html, /&lt;img/); assert.ok(html.includes('NATIVE_FAILURE'));
});

test('directory cap reports incomplete evidence instead of truncating seven-day totals', t => {
  const root = setup(t), f = hourlyFixture(root);
  for (let i = 0; i < 4097; i++) f.write(`certification-worker/states/${i.toString(16).padStart(64, '0')}.json`, {});
  const m = createCollectorModel({ runRoot: root, now: () => NOW }).build();
  assert.equal(m.certification.detail_state, 'LIMIT_EXCEEDED'); assert.equal(m.certification.hourly.state, 'UNKNOWN');
});

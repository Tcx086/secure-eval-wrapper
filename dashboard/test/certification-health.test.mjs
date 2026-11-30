import test from 'node:test';
import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { certificationHealth } from '../lib/certification-health.mjs';
const H = 3600000, D = 86400000, start = 18*H+37*60000;
const identity = hour => ({ run_id: 'run', venue: 'binance', capability: 'MBP_L2', product: 'l2', instrument: 'BTC', start_ms: hour*H, end_ms: (hour+1)*H });
const id = i => createHash('sha256').update(JSON.stringify(i, Object.keys(i).sort())).digest('hex');
function fixture() {
  const files = {}, contract = { run_id: 'run', commit_sha: 'commit', continuous_session: { start_ms: start }, start_ms: start, end_ms: D,
    expected_segments: Array.from({ length: 6 }, (_, n) => identity(18+n)) };
  const reason = 'binance:MBP_L2:PRODUCER_FAILED';
  const row = { schema_version: 'v2-certification-state-v1', id: id(identity(18)), job: { identity: identity(18) }, state: 'TERMINAL_UNCERTIFIED', reason, first_failure: reason };
  const status = { completed: 0, durable_failed: 0, blocked_predecessor: 0, terminal_uncertified: 1, runnable_ready: 0, runnable_active: 0, total_unresolved_debt: 1, failure: reason };
  files['continuous-session.json'] = { schema_version: 'v2-continuous-session-v1', start_ms: start, run_id: 'run', commit: 'commit' };
  files['run-contracts/0.json'] = contract;
  files[`certification-worker/states/${row.id}.json`] = row;
  files['certification-worker/recent-states.json'] = { schema_version: 'v2-recent-certification-states-v1', entries: [row] };
  const reader = { read: (_root, name) => ({ data: files[name], available: !!files[name] }) };
  const run = (now = 19*H) => certificationHealth(reader, '/root', contract, status, now);
  return { files, contract, status, row, run, reader };
}
test('legacy startup remains uncertified with retained native failure and bounded grace', () => {
  const f=fixture(); const v=f.run(); assert.equal(v.debt,0); assert.equal(v.failure,null); assert.equal(v.startup_uncertified,1);
  assert.equal(v.startup_classification,'LEGACY_UNCERTIFIED_BOUNDARY'); assert.equal(f.status.failure,f.row.first_failure);
  assert.equal(f.run(20*H+599999).debt,0); assert.equal(f.run(20*H+600000).debt,1);
});
test('explicit startup failure, different reason and malformed counters stay faults', () => {
  for (const mutate of [f=>{ f.row.state='FAILED';f.status.durable_failed=1;f.status.terminal_uncertified=0; },
    f=>{f.row.reason='WRITE_FAILED';}, f=>{f.status.total_unresolved_debt=0;}, f=>{f.row.job.identity.run_id='foreign';}]) {
    const f=fixture();mutate(f);assert.ok(f.run().failure);
  }
});
test('full hour failures are immediate even within grace', () => {
  const f=fixture(), i=identity(19);
  f.files['certification-worker/recent-states.json'].entries.push({ ...f.row,id:id(i),job:{identity:i},state:'FAILED',reason:'BAD_BYTES',first_failure:'BAD_BYTES' });
  f.status.durable_failed=1; f.status.total_unresolved_debt=2;
  assert.equal(f.run(20*H).debt,1);assert.ok(f.run(20*H).failure);
});
test('pending work has a deadline; missing work does not stay green forever', () => {
  const f=fixture(),i=identity(19);
  f.files['certification-worker/recent-states.json'].entries.push({schema_version:'v2-certification-state-v1',id:id(i),job:{identity:i},state:'READY'});
  f.status.runnable_ready=1;f.status.total_unresolved_debt=2;
  assert.equal(f.run(20*H+599999).debt,0);assert.equal(f.run(20*H+600000).debt,1);
});
test('a completed full hour does not invent certification for startup', () => {
  const f=fixture(),i=identity(19);
  f.files['certification-worker/recent-states.json'].entries.push({schema_version:'v2-certification-state-v1',id:id(i),job:{identity:i},state:'COMPLETED',certificate_hash:'c'.repeat(64)});
  f.status.completed=1;assert.equal(f.run(20*H+600000).debt,0);assert.equal(f.run(20*H+600000).startup_uncertified,1);
});
test('midnight keeps previous day deadline and startup classification', () => {
  const f=fixture(); const next={...f.contract,start_ms:D,end_ms:2*D,expected_segments:Array.from({length:24},(_,n)=>identity(24+n))};
  f.files[`run-contracts/${D}.json`]=next;
  const result=certificationHealth(f.reader,'/root',next,f.status,D+600000);
  assert.equal(result.startup_uncertified,1); assert.equal(result.debt,5);
});
test('duplicate and foreign recent entries cannot suppress faults', () => {
  const f=fixture();f.files['certification-worker/recent-states.json'].entries.push({...f.row});assert.equal(f.run().state,'UNKNOWN');assert.ok(f.run().failure);
});
test('missing old hours remain debt after the previous-day window rolls away',()=>{
  const f=fixture(), next={...f.contract,start_ms:D,end_ms:2*D,expected_segments:Array.from({length:24},(_,n)=>identity(24+n))};
  f.files[`run-contracts/${D}.json`]=next;
  const result=certificationHealth(f.reader,'/root',next,f.status,D+H);
  assert.equal(result.debt,5);
});

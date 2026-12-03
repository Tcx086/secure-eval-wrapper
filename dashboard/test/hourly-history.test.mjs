import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdtempSync, rmSync, symlinkSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { createHourlyHistory } from '../lib/hourly-history.mjs';
import { createArtifactReader } from '../lib/microstructure-readers.mjs';
import { createCollectorModel } from '../lib/collector-model.mjs';
import { createCollectorServer } from '../collector-server.mjs';
import { renderCollector } from '../public/collector-app.js';
import { historyFixture, NOW, DAY, HOUR } from './hourly-history-fixtures.mjs';
const setup = t => { const root=mkdtempSync(join(tmpdir(),'history-ui-'));t.after(()=>rmSync(root,{recursive:true,force:true}));return root; };

test('older dates outside recent index retain failures and startup boundaries; metadata reads and cache stay bounded', t => {
  const root=setup(t); historyFixture(root);const reader=createArtifactReader(),reads=[];
  const history=createHourlyHistory({reader:{read(...args){reads.push(args[1]);return reader.read(...args);}}});
  const old=history(root,'2026-10-20',NOW);
  assert.equal(old.hourly.state,'AVAILABLE');assert.equal(old.hourly.hours.length,6);
  assert.equal(old.hourly.full_hours.failed,1);assert.equal(old.hourly.full_hours.passed,4);
  assert.equal(old.hourly.boundary_hours.uncertified_segments,1);assert.equal(old.scope.current_date,'2026-10-23');
  assert.equal(reads.filter(p=>p.startsWith('certification-worker/states/')).length,6);
  assert.ok(reads.every(p=>/^(v2-run-contract.json|continuous-session.*json|run-contracts\/\d+\.json|certification-worker\/states\/[a-f0-9]{64}.json)$/.test(p)));
  assert.equal(history(root,'2026-10-20',NOW+1000),old);
  assert.equal(reads.filter(p=>p.startsWith('certification-worker/states/')).length,6);
  history(root,'2026-10-20',NOW+30000);
  assert.equal(reads.filter(p=>p.startsWith('certification-worker/states/')).length,12);
});

test('invalid dates and contract bounds cannot select foreign files or silently fall back to today', t => {
  const root=setup(t),f=historyFixture(root),history=createHourlyHistory();
  for(const date of ['../2026-10-20','2026-02-30','2026-10-19','2026-10-24','invalid']) assert.equal(history(root,date,NOW).hourly.state,'UNKNOWN');
  const day=Math.floor(NOW/DAY)*DAY;
  for (const mutate of [c=>c.run_id='foreign',c=>c.commit_sha='foreign',c=>c.end_ms+=DAY,c=>c.expected_segments=Array(1025).fill(c.expected_segments[0])]) {
    const c=structuredClone(f.contracts.at(-1));mutate(c);f.write(`run-contracts/${day}.json`,c);
    assert.equal(createHourlyHistory()(root,'2026-10-23',NOW).hourly.state,'UNKNOWN');
  }
});

test('missing, invalid, foreign and escaped state files never produce a false PASS', t => {
  const root=setup(t),f=historyFixture(root),entry=f.entries[2],path=`certification-worker/states/${entry.id}.json`;
  rmSync(join(root,path));assert.equal(createHourlyHistory()(root,'2026-10-20',NOW).hourly.full_hours.unknown,1);
  for (const bad of [{...entry,id:'0'.repeat(64)},{...entry,certificate_hash:null},{...entry,job:{identity:{...entry.job.identity,run_id:'foreign'}}},{padding:'x'.repeat(16385)}]) {
    f.write(path,bad);assert.equal(createHourlyHistory()(root,'2026-10-20',NOW).hourly.state,'UNKNOWN');
  }
});

test('escaped state symlinks never produce PASS', {skip:process.platform==='win32'?'File symlinks require Windows privilege; exercised on Linux CI':false}, t => {
  const root=setup(t),f=historyFixture(root),entry=f.entries[2],path=`certification-worker/states/${entry.id}.json`;
  rmSync(join(root,path));symlinkSync(join(setup(t),'outside'),join(root,path));
  assert.equal(createHourlyHistory()(root,'2026-10-20',NOW).hourly.hours[2].result,'UNKNOWN');
});

test('history API stays read-only and does not replace current health, session counters or current-day projection', async t => {
  const root=setup(t);historyFixture(root);const model=createCollectorModel({runRoot:root,now:()=>NOW});
  const before=model.build(), historical=model.hourlyHistory('2026-10-20'), after=model.build();
  assert.deepEqual(after.certification,before.certification);assert.deepEqual(after.health,before.health);
  const html=renderCollector(after,{history:{date:historical.date,result:historical}});
  assert.match(html,/Selected UTC date: 2026-10-20/);assert.match(html,/Whole-session totals/);assert.match(html,/CONNECTION_LOST/);
  const unknown=renderCollector(after,{history:{date:'2026-10-20',error:true}});
  assert.match(unknown,/Selected date unavailable/);assert.match(unknown,/Whole-session totals/);assert.doesNotMatch(unknown,/class="hourly-table"/);
  const server=createCollectorServer({runRoot:root,now:()=>NOW});await new Promise(r=>server.listen(0,'127.0.0.1',r));t.after(()=>new Promise(r=>server.close(r)));
  const url=`http://127.0.0.1:${server.address().port}/api/collector/hourly/2026-10-20`;
  assert.equal((await (await fetch(url)).json()).hourly.full_hours.failed,1);
  assert.equal((await fetch(url,{method:'POST'})).status,405);
});

test('UTC rollover invalidates live hourly cache immediately', t => {
  const root=setup(t);historyFixture(root);let clock=Math.floor(NOW/DAY)*DAY-1;
  const model=createCollectorModel({runRoot:root,now:()=>clock});const before=model.build();clock+=2;const after=model.build();
  assert.equal(before.certification.history_scope.current_date,'2026-10-22');assert.equal(after.certification.history_scope.current_date,'2026-10-23');
  assert.equal(after.certification.hourly.hours[0].start_ms,Math.floor(NOW/DAY)*DAY);
  assert.notDeepEqual(before.certification.hourly,after.certification.hourly);
});

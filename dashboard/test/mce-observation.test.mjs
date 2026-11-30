import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdtempSync, writeFileSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { get } from 'node:http';
import { createMceObservation } from '../lib/mce-observation.mjs';
import { followingModel } from '../lib/follow-collector.mjs';
import { renderCollector } from '../public/collector-app.js';
import { createCollectorServer } from '../collector-server.mjs';

const NOW = 1792652000000;
const receipt = (state='AWAITING_AUTHORIZATION') => ({schema_version:'dashboard-mce-observation-v1',authority:'READ_ONLY_MCE_METADATA',at:new Date(NOW).toISOString(),state,
  source_total:50,source_enabled:29,authorized:false,sources:[{name:'<script>unsafe</script>',source_id:'public-test',enabled:true,interval_seconds:60,last_cycle_status:'NOT_STARTED'}]});

test('prepared, absent and stale MCE are not reported as running',()=>{
  const root=mkdtempSync(join(tmpdir(),'mce-projection-'));
  try {
    let clock=NOW; const read=createMceObservation(root,()=>clock);
    assert.equal(read().state,'UNKNOWN');
    writeFileSync(join(root,'mce.json'),JSON.stringify(receipt()));
    assert.equal(read().state,'AWAITING_AUTHORIZATION');
    const html=renderCollector({mce:read()},{view:'mce'});
    assert.match(html,/data-view="mce" aria-pressed="true"/);
    assert.match(html,/Prepared · awaiting authorization/);
    assert.match(html,/29 \/ 50/);assert.doesNotMatch(html,/<script>unsafe/);
    clock+=90001;
    assert.equal(read().state,'UNKNOWN');
    assert.doesNotMatch(renderCollector({mce:read()},{view:'mce'}),/<strong>Running<\/strong>/);
  } finally {rmSync(root,{recursive:true,force:true});}
});

test('disconnection withholds retained live state, CPU and storage freshness',()=>{
  const value={...receipt('RUNNING'),observation:{state:'FRESH'},resources:{cpu_percent:12.34,memory_current:123456},storage:{state:'OK',total_bytes:100,utilization_percent:12.34}};
  const html=renderCollector({mce:value},{view:'mce',disconnected:true});
  assert.match(html,/Dashboard disconnected/);assert.doesNotMatch(html,/12\.3%|<strong>Running<\/strong>|is-live/);
  assert.match(html,/NOT DUE means no request was scheduled/);
});

test('idle polling keeps its own status separate from recorded attempts and timestamps',()=>{
  const value={...receipt('RUNNING'),observation:{state:'FRESH'},sources:[
    {name:'Public source',enabled:true,last_cycle_status:'NOT_DUE',last_attempt_status:'SUCCESS',last_attempt_recorded_at:'2026-10-22T07:24:29Z',last_attempt_added:20},
    {name:'Limited source',enabled:true,last_cycle_status:'NOT_DUE',last_attempt_status:'RATE_LIMITED',last_attempt_recorded_at:'2026-10-22T07:24:29Z',last_attempt_added:0},
    {name:'Unobserved source',enabled:true,last_cycle_status:'NOT_DUE',last_attempt_status:'NO_RECORDED_ATTEMPT'},
  ]};
  const html=renderCollector({mce:value},{view:'mce'});
  assert.match(html,/This cycle/);assert.match(html,/Last recorded attempt/);
  assert.match(html,/Recorded at · UTC/);assert.match(html,/2026-10-22 07:24:29 UTC/);
  assert.match(html,/NOT DUE/);assert.match(html,/SUCCESS/);assert.match(html,/RATE LIMITED/);
  assert.match(html,/NO RECORDED ATTEMPT/);assert.doesNotMatch(html,/NOT CHECKED/);
  const disconnected=renderCollector({mce:value},{view:'mce',disconnected:true});
  assert.match(disconnected,/UNKNOWN/);assert.match(disconnected,/SUCCESS/);
  assert.match(disconnected,/Recorded results and their cycle timestamps are retained separately/);
  const stopped={...value,state:'STOPPED',sources:value.sources.map(row=>({...row,last_cycle_status:'STOPPED'}))};
  const retained=renderCollector({mce:stopped},{view:'mce'});
  assert.match(retained,/Stopped/);assert.match(retained,/STOPPED/);
  assert.match(retained,/SUCCESS/);assert.doesNotMatch(retained,/NOT CHECKED/);
});

test('independent dashboard follows a new native campaign without changing its code release',()=>{
  const root=mkdtempSync(join(tmpdir(),'follow-native-')), file=join(root,'collector.json');
  const write=id=>writeFileSync(file,JSON.stringify({run_id:id,runtime_root:`/runtime/${id}`,factual_root:`/factual/${id}`,dataset_root:`/published/${id}`}));
  try {
    const model=followingModel({followCollectorConfig:file},x=>({options:x}));
    write('first-run');const first=model();assert.equal(first.options.runRoot,join('/factual','first-run','first-run'));
    assert.equal(model(),first);write('second-run');assert.equal(model().options.stateRoot,'/runtime/second-run');
    writeFileSync(file,'{}');assert.throws(model,/target unavailable/);
  } finally {rmSync(root,{recursive:true,force:true});}
});

test('MCE endpoint remains read-only, same-origin, and contains only the observer receipt',async()=>{
  const root=mkdtempSync(join(tmpdir(),'mce-http-'));writeFileSync(join(root,'mce.json'),JSON.stringify(receipt()));
  const server=createCollectorServer({hostObservationRoot:root,now:()=>NOW});
  await new Promise(resolve=>server.listen(0,'127.0.0.1',resolve));
  try {
    const url=`http://127.0.0.1:${server.address().port}/api/mce`;
    const response=await fetch(url);assert.equal(response.status,200);assert.equal((await response.json()).state,'AWAITING_AUTHORIZATION');
    assert.equal((await fetch(url,{method:'POST'})).status,405);
    const hostile = await new Promise((resolve,reject)=>get(url,{headers:{Host:'external.example'}},r=>{r.resume();resolve(r.statusCode);}).on('error',reject));
    assert.equal(hostile,403);
    assert.equal((await fetch(url.replace('/api/mce','/api/mce/start'))).status,404);
  } finally {await new Promise(resolve=>server.close(resolve));rmSync(root,{recursive:true,force:true});}
});

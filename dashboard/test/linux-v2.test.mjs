import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdtempSync, mkdirSync, writeFileSync, rmSync, symlinkSync, readFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join, dirname } from 'node:path';
import { createHash } from 'node:crypto';
import { createCollectorModel } from '../lib/collector-model.mjs';
import { createRunHistory } from '../lib/collector-history.mjs';
import { createArtifactReader, TAIL_BYTES, V2_CONTRACT_BYTES } from '../lib/microstructure-readers.mjs';
import { createV2Inputs } from '../lib/v2-inputs.mjs';
import { renderDiagnostics as renderCollector } from '../public/collector-app.js';
const NOW=Date.parse('2026-10-10T19:00:00Z');
function fixture(t) {
 const sandbox=mkdtempSync(join(tmpdir(),'dashboard-v2-')), root=join(sandbox,'run'); t.after(()=>rmSync(sandbox,{recursive:true,force:true}));
 const write=(name,x)=>{const p=join(root,name);mkdirSync(dirname(p),{recursive:true});writeFileSync(p,JSON.stringify(x)+'\n');};
 write('v2-run-contract.json',{schema_version:'microstructure-v2-run-contract-v1',run_id:'fixture-v2',start_ms:NOW-60000,end_ms:NOW+60000,expected_segments:[{venue:'binance',instrument:'BTCUSDT',capability:'MBP_L2'}]});
 const status={at:NOW,updated_at:new Date(NOW).toISOString(),capture_state:'RUNNING',capture_result:'PENDING',landing_health:'HEALTHY',normalization_rejections:0,lanes:[{venue:'binance',symbol:'BTCUSDT',trust_state:'LIVE',last_event:NOW,normalized_facts:123,persisted_facts:120,sequence_mismatches:0}]};
 write('l2-state/fixture-v2/status.json',status);
 write(`raw-receipts/${'a'.repeat(64)}.json`,{schema_version:'v2-raw-landing-receipt-v1',landing:{files:[{relative_path:'facts/a.parquet',venue:'binance',observation_kind:'TRADE',symbol:'BTCUSDT',row_count:17,max_available_time:new Date(NOW-1000).toISOString()}]}});
 write('trade-state/producer-diagnostics/binance-perp.jsonl',{utc:new Date(NOW-5000).toISOString(),event_type:'WS_FIRST_FACT'});
 return {root,write,status,model:()=>createCollectorModel({runRoot:root,now:()=>NOW})};
}
test('native V2 displays configured lanes, genuine landing counts and source diagnostics without inventing receive times',t=>{
 const f=fixture(t), before=readFileSync(join(f.root,'l2-state/fixture-v2/status.json'));
 const m=f.model().build();assert.equal(m.service_state,'ONLINE');assert.equal(m.run.status,'RUNNING');assert.equal(m.l2_lanes.length,1);
 assert.equal(m.l2_lanes[0].persisted,120);assert.equal(m.trade_lanes[0].persisted,17);assert.equal(m.trade_lanes[0].captured,null);assert.equal(m.trade_lanes[0].last_event,null);
 assert.equal(m.throughput.rows_persisted,120);assert.match(m.throughput.scope,/L2 only/);assert.equal(m.v2_observation.producers[0].observation,'WS_FIRST_FACT');
 assert.match(renderCollector(m),/V2 persisted source records/);assert.deepEqual(readFileSync(join(f.root,'l2-state/fixture-v2/status.json')),before);
});
test('seven-day hourly contract remains visible with a bounded contract-only byte allowance',t=>{
 const f=fixture(t), contract=JSON.parse(readFileSync(join(f.root,'v2-run-contract.json')));
 contract.end_ms=contract.start_ms+604800000;contract.contract_hash='c'.repeat(64);
 contract.expected_segments=Array.from({length:2704},(_,i)=>({schema_version:'exact-l2-frame-v1',run_id:contract.run_id,venue:'binance',product:'perpetual_l2',instrument:'BTCUSDT',capability:'MBP_L2',source:'binance-public',source_contract_version:'1',start_ms:NOW+Math.floor(i/16)*3600000,end_ms:NOW+(Math.floor(i/16)+1)*3600000}));
 f.write('v2-run-contract.json',contract);const before=readFileSync(join(f.root,'v2-run-contract.json'));
 assert.ok(before.length>TAIL_BYTES);assert.ok(before.length<V2_CONTRACT_BYTES);
 const m=f.model().build();assert.equal(m.run.run_id,contract.run_id);assert.equal(m.run.requested_duration_ms,604800000);assert.equal(m.service_state,'ONLINE');assert.equal(m.l2_lanes[0].persisted,120);
 f.write('v2-acquisition-terminal.json',{schema_version:'v2-acquisition-terminal-v1',run_id:contract.run_id,contract_hash:contract.contract_hash,result:'FAIL',failures:['retained failure']});
 assert.equal(createRunHistory()(dirname(f.root),NOW).runs[0].readiness_result,'FAIL');
 assert.deepEqual(readFileSync(join(f.root,'v2-run-contract.json')),before);
 const reader=createArtifactReader();f.write('ordinary.json',{padding:'x'.repeat(TAIL_BYTES)});assert.equal(reader.read(f.root,'ordinary.json').available,false);
 f.write('v2-run-contract.json',{...contract,padding:'x'.repeat(V2_CONTRACT_BYTES)});
 assert.equal(reader.read(f.root,'v2-run-contract.json').available,false);assert.equal(f.model().build().run.run_id,null);
});
test('stale native timestamps cannot become ONLINE from a fresh file mtime; failures stay visible',t=>{
 const f=fixture(t);f.status.updated_at=new Date(NOW-60000).toISOString();f.status.at=NOW-60000;f.status.capture_error='fixture disk error';f.status.capture_result='FAIL';f.status.landing_health='FAILED';f.status.lanes[0].sequence_mismatches=1;f.write('l2-state/fixture-v2/status.json',f.status);
 const m=f.model().build();assert.equal(m.service_state,'UNKNOWN');assert.equal(m.overall_state,'DEGRADED');assert.ok(m.alerts.some(x=>x.code==='SEQUENCE_MISMATCH'));assert.ok(m.alerts.some(x=>x.code==='PERSISTENCE_FAILED'));assert.equal(m.run.capture_error,'fixture disk error');
});
test('long-running receipt totals cross 512, stay cached, and refuse partial totals above the new bound',t=>{
 const f=fixture(t), reader=createArtifactReader();let receiptReads=0;
 const read=createV2Inputs({read:(root,name,...args)=>{if(name.startsWith('raw-receipts/'))receiptReads++;return reader.read(root,name,...args);}});
 const receipt=i=>({schema_version:'v2-raw-landing-receipt-v1',landing:{files:[{relative_path:`facts/${i}.parquet`,venue:'binance',observation_kind:'TRADE',symbol:'BTCUSDT',row_count:2,max_available_time:new Date(NOW-1000).toISOString()}]}});
 for(let i=0;i<512;i++)f.write(`raw-receipts/${i.toString(16).padStart(64,'0')}.json`,receipt(i));
 const first=read(f.root,NOW).raw;
 assert.equal(first.state,'AVAILABLE');assert.equal(first.products[0].persisted,1041);
 const reads=receiptReads;
 f.write(`raw-receipts/${(512).toString(16).padStart(64,'0')}.json`,receipt(512));
 assert.strictEqual(read(f.root,NOW+29999).raw,first);assert.equal(receiptReads,reads);
 assert.equal(read(f.root,NOW+30000).raw.products[0].persisted,1043);
 for(let i=513;i<8191;i++)f.write(`raw-receipts/${i.toString(16).padStart(64,'0')}.json`,receipt(i));
 const full=read(f.root,NOW+60000).raw;
 assert.equal(full.state,'AVAILABLE');assert.equal(full.products[0].persisted,16399);
 f.write(`raw-receipts/${(8191).toString(16).padStart(64,'0')}.json`,receipt(8191));
 const exceeded=read(f.root,NOW+90000).raw;
 assert.equal(exceeded.state,'UNAVAILABLE');assert.equal(exceeded.error,'RECEIPT_LIMIT_EXCEEDED');assert.deepEqual(exceeded.products,[]);
 rmSync(join(f.root,`raw-receipts/${(8191).toString(16).padStart(64,'0')}.json`));
 assert.equal(read(f.root,NOW+120000).raw.products[0].persisted,16399);
 const next=fixture(t);assert.equal(read(next.root,NOW+120001).raw.products[0].persisted,17);
});

test('receipt byte budget still refuses partial totals',t=>{
 const f=fixture(t);
 const large={schema_version:'v2-raw-landing-receipt-v1',landing:{files:[]},padding:'x'.repeat(250*1024)};
 for(let i=0;i<262;i++)f.write(`raw-receipts/${i.toString(16).padStart(64,'0')}.json`,large);
 assert.equal(f.model().build().trade_lanes[0].persisted,17,'complete totals beyond the old 8 MiB cap stay available');
 f.write(`raw-receipts/${(262).toString(16).padStart(64,'0')}.json`,large);
 const m=f.model().build();assert.equal(m.v2_observation.raw_landing.error,'INVALID_OR_OVERSIZED_RECEIPTS');assert.equal(m.trade_lanes[0].persisted,null);
});

test('invalid receipts and symlink escapes still refuse partial totals',t=>{
 const f=fixture(t);f.write(`raw-receipts/${'b'.repeat(64)}.json`,{});
 let m=f.model().build();assert.equal(m.v2_observation.raw_landing.state,'UNAVAILABLE');assert.equal(m.trade_lanes[0].persisted,null);
 const g=fixture(t);rmSync(join(g.root,'raw-receipts'),{recursive:true});symlinkSync(f.root,join(g.root,'raw-receipts'),process.platform === 'win32' ? 'junction' : 'dir');
 m=g.model().build();assert.equal(m.v2_observation.raw_landing.state,'UNAVAILABLE');assert.equal(m.trade_lanes[0].persisted,null);
});
test('native terminal failure remains STOPPED/failed, not recertified by the view',t=>{
 const f=fixture(t);f.write('v2-acquisition-terminal.json',{schema_version:'v2-acquisition-terminal-v1',run_id:'fixture-v2',result:'FAIL',failures:['fixture integrity failure'],maintenance_quiescent:false});
 const m=f.model().build();assert.equal(m.service_state,'STOPPED');assert.equal(m.run.status,'FAILED');assert.equal(m.overall_state,'STOPPED');assert.ok(m.alerts.some(x=>x.code==='TERMINAL_FAILED'));
 assert.equal(m.active_run,null);assert.equal(m.last_run.run_id,'fixture-v2');
 assert.ok(m.historical_alerts.some(x=>x.code==='TERMINAL_FAILED' && x.severity==='CRITICAL'));
 assert.ok(!m.current_alerts.some(x=>x.code==='TERMINAL_FAILED'));
});

test('main native acquisition, reconciliation failure and final certificate remain distinct',t=>{
 const f=fixture(t), contract=JSON.parse(readFileSync(join(f.root,'v2-run-contract.json')));
 contract.contract_hash='c'.repeat(64);f.write('v2-run-contract.json',contract);
 const terminal={schema_version:'v2-acquisition-terminal-v1',run_id:contract.run_id,contract_hash:contract.contract_hash,result:'PASS',maintenance_quiescent:true};
 for(const patch of [{run_id:'other'},{contract_hash:'other'},{schema_version:'other'}]) {
   f.write('v2-acquisition-terminal.json',{...terminal,...patch,result:'FAIL'});
   const active=f.model().build();assert.equal(active.service_state,'ONLINE');assert.equal(active.active_run.run_id,contract.run_id);
 }
 f.write('v2-acquisition-terminal.json',terminal);
 let m=f.model().build();assert.equal(m.service_state,'STOPPED');assert.equal(m.active_run,null);assert.equal(m.run.readiness_result,'UNKNOWN');
 const history=()=>createRunHistory()(dirname(f.root),NOW).runs.find(r=>r.run_id===contract.run_id);
 assert.equal(history().readiness_result,'UNKNOWN');
 const failed={schema_version:'v2-native-terminal-v1',run_id:contract.run_id,contract_hash:contract.contract_hash,result:'FAIL',readiness_result:'FAIL',reason:'Native reconciliation rejected owner proof'};
 f.write('v2-run-certificate.json',failed);
 m=f.model().build();assert.equal(m.run.readiness_result,'FAIL');assert.equal(m.last_run.status,'FAILED');assert.equal(m.overall_state,'STOPPED');
 assert.ok(m.historical_alerts.some(a=>a.code==='READINESS_FAILED' && a.severity==='CRITICAL'));
 assert.ok(m.certification.blockers.includes(failed.reason));assert.equal(m.current_alerts.length,0);
 assert.ok(history().findings.some(a=>a.message===failed.reason));
 const certificate={schema_version:'hourly-run-certificate-v1',run_id:contract.run_id,contract_hash:contract.contract_hash,result:'PASS',readiness_result:'PASS',acquisition_terminal_hash:createHash('sha256').update(readFileSync(join(f.root,'v2-acquisition-terminal.json'))).digest('hex')};
 for(const patch of [{run_id:'other'},{contract_hash:'other'},{acquisition_terminal_hash:'other'}]) {
   f.write('v2-run-certificate.json',{...certificate,...patch});assert.equal(f.model().build().run.readiness_result,'UNKNOWN');
 }
 f.write('v2-run-certificate.json',certificate);assert.equal(f.model().build().run.readiness_result,'PASS');assert.equal(history().readiness_result,'PASS');
 f.write('terminal-failure.json',{schema_version:'v2-content-integrity-failure-v1',run_id:contract.run_id,result:'FAIL',reason:'CANONICAL_CONTENT_MUTATED'});
 assert.equal(f.model().build().run.readiness_result,'FAIL');assert.equal(history().readiness_result,'FAIL');
});


test('continuous session uses a daily contract and bounded recent states without losing hourly view',t=>{
 const f=fixture(t),HOUR=3600000,day=Math.floor(NOW/86400000)*86400000;
 const old=JSON.parse(readFileSync(join(f.root,'v2-run-contract.json')));
 rmSync(join(f.root,'v2-run-contract.json'));
 const identity={run_id:'fixture-v2',source:'binance-public',capability:'MBP_L2',venue:'binance',product:'perpetual_l2',instrument:'BTCUSDT',schema_version:'1',source_contract_version:'1',start_ms:NOW-HOUR,end_ms:NOW};
 const contract={...old,commit_sha:'a'.repeat(40),start_ms:day,end_ms:day+86400000,expected_segments:[identity],continuous_session:{start_ms:day-86400000}};
 f.write('continuous-session.json',{schema_version:'v2-continuous-session-v1',run_id:old.run_id,commit:'a'.repeat(40),start_ms:day-86400000});
 f.write(`run-contracts/${day}.json`,contract);
 const row={schema_version:'v2-certification-state-v1',id:'a'.repeat(64),recorded_file:'a'.repeat(64)+'.json',state:'COMPLETED',certificate_hash:'c'.repeat(64),updated_at:new Date(NOW).toISOString(),job:{identity}};
 f.write('certification-worker/recent-states.json',{schema_version:'v2-recent-certification-states-v1',entries:[row,{...row,id:'b'.repeat(64),recorded_file:'b'.repeat(64)+'.json',job:{identity:{...identity,start_ms:day-HOUR,end_ms:day}}}]});
 const model=f.model().build();
 assert.equal(model.service_state,'ONLINE');
 assert.equal(model.certification.hourly.state,'AVAILABLE');
 assert.equal(model.certification.hourly.hours[0].result,'PASS');
});

test('stopped continuous sessions retain last run and failures after later UTC days without inventing PASS',t=>{
 const f=fixture(t),DAY=86400000,day=Math.floor(NOW/DAY)*DAY;
 const old=JSON.parse(readFileSync(join(f.root,'v2-run-contract.json')));
 rmSync(join(f.root,'v2-run-contract.json'));
 const contract={...old,commit_sha:'a'.repeat(40),contract_hash:'c'.repeat(64),start_ms:day,end_ms:day+DAY,continuous_session:{start_ms:day}};
 f.write('continuous-session.json',{schema_version:'v2-continuous-session-v1',run_id:old.run_id,commit:contract.commit_sha,start_ms:day});
 f.write(`run-contracts/${day}.json`,contract);
 const terminal={schema_version:'v2-continuous-session-terminal-v1',run_id:old.run_id,result:'STOPPED_WITH_EVIDENCE',
   daily_contract_hashes:[contract.contract_hash],failures:[],certification:{as_of:new Date(NOW).toISOString()}};
 f.write('continuous-session-terminal.json',terminal);
 const before=readFileSync(join(f.root,'continuous-session-terminal.json'));
 const model=()=>createCollectorModel({runRoot:f.root,now:()=>NOW+7*DAY}).build();
 let m=model();assert.equal(m.service_state,'STOPPED');assert.equal(m.active_run,null);assert.equal(m.last_run.run_id,old.run_id);
 assert.equal(m.run.readiness_result,'UNKNOWN');
 const history=()=>createRunHistory()(dirname(f.root),NOW+7*DAY).runs[0];
 assert.equal(history().run_id,old.run_id);assert.equal(history().readiness_result,'UNKNOWN');
 assert.deepEqual(readFileSync(join(f.root,'continuous-session-terminal.json')),before);
 terminal.failures=['Retained source coverage gap'];f.write('continuous-session-terminal.json',terminal);
 m=model();assert.equal(m.run.readiness_result,'FAIL');assert.equal(history().readiness_result,'FAIL');
 assert.ok(m.historical_alerts.some(a=>a.code==='READINESS_FAILED'));
 terminal.certification.as_of=new Date(day+DAY+60000).toISOString();f.write('continuous-session-terminal.json',terminal);
 assert.equal(model().last_run.run_id,old.run_id,'finalization across midnight keeps the prior daily contract');
 terminal.daily_contract_hashes=['d'.repeat(64)];f.write('continuous-session-terminal.json',terminal);
 assert.equal(model().run.run_id,null,'a terminal receipt cannot select a foreign daily contract');
 assert.equal(history(),undefined);
});

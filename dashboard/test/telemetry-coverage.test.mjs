import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdtempSync, mkdirSync, writeFileSync, renameSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join, dirname } from 'node:path';
import { createCollectorModel } from '../lib/collector-model.mjs';
import { renderCollector } from '../public/collector-app.js';
import { createArtifactReader } from '../lib/microstructure-readers.mjs';
import { validateHealth, heartbeat, validateHeartbeat } from '../../monitoring/contract.mjs';
const NOW = Date.parse('2026-10-10T19:00:00Z'), iso = ms => new Date(ms).toISOString();
function fixture(t) {
  const root=mkdtempSync(join(tmpdir(),'telemetry-coverage-')); t.after(()=>rmSync(root,{recursive:true,force:true}));
  const write=(name,x)=>{const p=join(root,name);mkdirSync(dirname(p),{recursive:true});writeFileSync(p+'.next',JSON.stringify(x)+'\n');renameSync(p+'.next',p);};
  write('v2-run-contract.json',{schema_version:'microstructure-v2-run-contract-v1',run_id:'test',start_ms:NOW-60000,end_ms:NOW+60000,expected_segments:[{venue:'binance',instrument:'BTCUSDT',capability:'MBP_L2'}],manifest:{products:[{venue:'deribit',instrument:'BTC',product:'option_state',required:true,cadence_ms:300000},{venue:'deribit',instrument:'BTC',product:'option_trade',required:true},{venue:'hyperliquid',instrument:'BTC',product:'market_state',required:true,cadence_ms:60000}]}});
  const status={updated_at:iso(NOW),capture_state:'RUNNING',lanes:[{venue:'binance',symbol:'BTCUSDT',trust_state:'LIVE',last_event:NOW,normalized_facts:12,persisted_facts:10,sequence_mismatches:2}]};
  write('l2-state/test/status.json',status);
  write(`raw-receipts/${'a'.repeat(64)}.json`,{schema_version:'v2-raw-landing-receipt-v1',landing:{files:[{relative_path:'x',venue:'binance',symbol:'BTCUSDT',observation_kind:'TRADE',row_count:10,max_available_time:iso(NOW-2000)}]}});
  const diag=(name,events)=>{write(`trade-state/producer-diagnostics/${name}.jsonl`,{});writeFileSync(join(root,`trade-state/producer-diagnostics/${name}.jsonl`),events.map(x=>JSON.stringify(x)).join('\n')+'\n');};
  let now=NOW;const model=createCollectorModel({runRoot:root,now:()=>now});
  return {root,write,diag,status,model,advance:ms=>now+=ms};
}
test('maps genuine polls and landed clocks without live trade or durable-write invention',t=>{
  const f=fixture(t);f.diag('deribit-option',[{utc:iso(NOW-1000),event_type:'POLL_COMPLETE',result:'COMPLETED'}]);
  const m=f.model.build(), trade=m.source_lanes.find(l=>l.stream==='TRADE'), option=m.source_lanes.find(l=>l.stream==='OPTION_STATE');
  assert.equal(trade.state,'UNKNOWN');assert.equal(trade.captured,null);assert.equal(trade.last_event,null);assert.equal(trade.persisted,10);
  assert.equal(trade.persisted_record.timestamp,iso(NOW-2000));assert.equal(trade.durable_write.state,'UNKNOWN');assert.equal(option.state,'POLLING_OK');
  assert.equal(m.source_lanes.find(l=>l.stream==='OPTION_TRADE').state,'UNKNOWN');assert.equal(m.freshness.persistence.timestamp,null);
  assert.equal(m.health.last_market_available_time,iso(NOW-2000));assert.ok(m.alerts.some(a=>a.code==='SEQUENCE_MISMATCH'));
  assert.match(renderCollector(m,{view:'diagnostics'}),/Telemetry Coverage/);
  const html=renderCollector(m,{view:'sources'});assert.ok(!html.includes('<table>'));assert.match(html,/—/);assert.match(html,/POLLING OK/);
});
test('later WebSocket recovery cannot hide a polling error; later successful poll recovers sampling',t=>{
  const f=fixture(t), events=[{utc:iso(NOW-3000),event_type:'POLL_COMPLETE',result:'COMPLETED'},{utc:iso(NOW-2000),event_type:'SOURCE_ERROR',cycle_id:'poll',message:'HTTP 502 <unsafe>'},{utc:iso(NOW-1000),event_type:'SOURCE_RECOVERY',result:'RECOVERED'}];
  f.diag('deribit-option',events);let m=f.model.build();assert.equal(m.source_lanes.find(l=>l.stream==='OPTION_STATE').state,'FAILED');assert.match(renderCollector(m,{view:'sources'}),/&lt;unsafe&gt;/);
  events.push({utc:iso(NOW),event_type:'POLL_COMPLETE',result:'COMPLETED'});f.diag('deribit-option',events);m=f.model.build();assert.equal(m.source_lanes.find(l=>l.stream==='OPTION_STATE').state,'POLLING_OK');assert.ok(m.source_lanes.find(l=>l.stream==='OPTION_STATE').last_error);
  f.advance(700000);assert.equal(f.model.build().source_lanes.find(l=>l.stream==='OPTION_STATE').state,'STALE');
});
test('distinct producer snapshots support rates, resets and stale snapshots never manufacture rates',t=>{
  const f=fixture(t), n={schema_version:'collector-source-telemetry-v1',run_id:'test',observed_at:iso(NOW),state:'RUNNING',lanes:[{venue:'binance',symbol:'BTCUSDT',stream:'TRADE',received:20,persisted:10,last_received:iso(NOW),last_durable_write:iso(NOW-100),connection:'CONNECTED'}]};
  f.write('trade-state/source-telemetry.json',n);assert.equal(f.model.build().source_lanes.find(l=>l.stream==='TRADE').receive_rate,null);
  f.advance(5000);n.observed_at=iso(NOW+5000);n.lanes[0].received=30;n.lanes[0].persisted=20;f.write('trade-state/source-telemetry.json',n);
  let l=f.model.build().source_lanes.find(l=>l.stream==='TRADE');assert.equal(l.receive_rate,2);assert.equal(l.persistence_rate,2);assert.equal(l.state,'LIVE');
  assert.equal(f.model.build().source_lanes.find(l=>l.stream==='TRADE').receive_rate,2);
  f.advance(40000);l=f.model.build().source_lanes.find(l=>l.stream==='TRADE');assert.equal(l.receive_rate,null);assert.equal(l.state,'STALE');
  n.observed_at=iso(NOW+45000);n.lanes[0].received=1;f.write('trade-state/source-telemetry.json',n);assert.equal(f.model.build().source_lanes.find(l=>l.stream==='TRADE').receive_rate,null);
});
test('mismatched and malformed producer snapshots are ignored',t=>{
  const f=fixture(t);for(const run_id of ['another','test']) {f.write('trade-state/source-telemetry.json',{schema_version:'collector-source-telemetry-v1',run_id,observed_at:iso(NOW),lanes:[{venue:'binance',symbol:'BTCUSDT',stream:'TRADE',received:-1,persisted:20,connection:'CONNECTED'}]});assert.equal(f.model.build().source_lanes.find(l=>l.stream==='TRADE').state,'UNKNOWN');}
});
test('L2 disconnect and recovery never borrow trade transport diagnostics',t=>{
  const f=fixture(t);f.diag('binance-perp',[{utc:iso(NOW-1000),event_type:'WS_CLOSE'}]);
  let m=f.model.build();assert.equal(m.source_lanes.find(l=>l.stream==='L2').last_disconnect,null);assert.equal(m.source_lanes.find(l=>l.stream==='TRADE').last_disconnect,iso(NOW-1000));
  f.write('l2-state/test/transport-diagnostics.jsonl',{run_id:'test',venue:'binance',timestamp_utc:iso(NOW-5000),event_type:'SOURCE_RECOVERY',result:'RECOVERED'});
  m=f.model.build();assert.equal(m.source_lanes.find(l=>l.stream==='L2').last_recovery,iso(NOW-5000));assert.equal(m.source_lanes.find(l=>l.stream==='TRADE').last_recovery,null);
});
test('bounded history skips incomplete tails and does not reread unchanged diagnostics',t=>{
  const f=fixture(t), reader=createArtifactReader();f.diag('binance-perp',Array.from({length:100},(_,i)=>({event_type:'X',i})));
  const file='trade-state/producer-diagnostics/binance-perp.jsonl', options={tail:true,limit:1024,history:4};
  const rows=reader.read(f.root,file,options).data;assert.equal(rows.length,4);assert.equal(rows.at(-1).i,99);
  const bytes=reader.metrics.bytes_read;reader.read(f.root,file,options);assert.equal(reader.metrics.bytes_read,bytes);assert.ok(bytes<=1024);
});

const native = lanes => ({schema_version:'collector-source-telemetry-v1',run_id:'test',runtime_instance_id:'session-1',started_at:iso(NOW-600000),observed_at:iso(NOW),state:'RUNNING',queue_rows:2,queue_bytes:20,spool_rows:3,spool_bytes:30,write_failure:null,lanes});
const lane = (stream='TRADE',venue='binance',symbol='BTCUSDT') => ({venue,symbol,stream,received:20,persisted:15,last_received:iso(NOW),last_transport_observed:iso(NOW),last_durable_write:iso(NOW-500),last_persisted_record:iso(NOW-1000),connection:'CONNECTED'});

test('L2 completion cannot stop raw sources; terminal run preserves raw failures without live rates',t=>{
  const f=fixture(t), n=native([lane()]);
  f.status.capture_state='CAPTURE_COMPLETE';f.write('l2-state/test/status.json',f.status);f.write('trade-state/source-telemetry.json',n);
  let m=f.model.build();assert.equal(m.source_lanes.find(l=>l.stream==='L2').state,'STOPPED');assert.equal(m.source_lanes.find(l=>l.stream==='TRADE').state,'LIVE');
  n.state='FAILED';f.write('trade-state/source-telemetry.json',n);
  m=f.model.build();assert.equal(m.source_lanes.find(l=>l.stream==='TRADE').state,'FAILED');assert.notEqual(m.overall_state,'HEALTHY');
  n.write_failure={at:iso(NOW),message:'raw landing interrupted'};f.write('trade-state/source-telemetry.json',n);
  f.write('v2-acquisition-terminal.json',{schema_version:'v2-acquisition-terminal-v1',run_id:'test',result:'FAIL'});
  m=f.model.build();assert.equal(m.service_state,'STOPPED');assert.equal(m.active_run,null);
  assert.ok(m.source_lanes.every(l=>l.state==='STOPPED' && l.receive_rate===null && l.durable_write.state==='STOPPED'));
  assert.ok(m.historical_alerts.some(a=>a.code==='RAW_PERSISTENCE_FAILED' && a.severity==='CRITICAL'));assert.equal(m.current_alerts.length,0);
});

test('stream data, raw persistence failure and sticky certification are independent; heartbeat contract stays valid',t=>{
  const f=fixture(t), n=native([lane()]);
  n.last_durable_write=iso(NOW-500);n.write_failure={at:iso(NOW),message:'durable landing failed'};
  f.write('trade-state/source-telemetry.json',n);
  f.write('certification-worker/status.json',{schema_version:'v2-certification-worker-status-v2',state:'FAILED',failure:'historical certification failure',total_unresolved_debt:24});
  const m=f.model.build(), l=m.source_lanes.find(x=>x.stream==='TRADE');
  assert.equal(l.state,'LIVE');assert.equal(l.pending_records,5);assert.equal(l.persistence_state,'FAILED');
  assert.equal(m.persistence.trade_queue_rows,2);assert.equal(m.persistence.trade_spool_rows,3);assert.equal(m.persistence.raw_pending_records,5);
  assert.equal(m.health.last_persisted_time,iso(NOW-500));assert.equal(m.certification.sticky_failure,'historical certification failure');
  assert.ok(m.alerts.some(a=>a.code==='RAW_PERSISTENCE_FAILED'));assert.ok(m.alerts.some(a=>a.code==='CERTIFICATION_FAILED'));
  validateHealth(m.health);validateHeartbeat(heartbeat(m.health),NOW);
  f.advance(40000);const stale=f.model.build();assert.equal(stale.persistence.trade_queue_rows,null);assert.equal(stale.source_lanes.find(x=>x.stream==='TRADE').state,'STALE');
  assert.ok(stale.alerts.some(a=>a.code==='RAW_PERSISTENCE_FAILED'));
});

test('quiet optional events require fresh transport; empty completed polling differs from overdue polling',t=>{
  const f=fixture(t), option={...lane('OPTION_TRADE','deribit','BTC'),received:0,persisted:0,last_received:null,last_durable_write:null,last_persisted_record:null};
  const poll={...lane('OPTION_STATE','deribit','BTC'),connection:'NOT_APPLICABLE',received:0,persisted:0,last_received:null,last_poll_success:iso(NOW),last_poll_records:0,expected_poll_interval_ms:300000};
  const n=native([option,poll]);f.write('trade-state/source-telemetry.json',n);
  let m=f.model.build(), o=m.source_lanes.find(l=>l.stream==='OPTION_TRADE'), p=m.source_lanes.find(l=>l.stream==='OPTION_STATE');
  assert.equal(o.state,'LIVE');assert.equal(o.observation_state,'NO_EVENT');assert.equal(o.last_event,null);
  assert.equal(p.state,'POLLING_OK');assert.equal(p.transport_state,'NOT_APPLICABLE');assert.equal(p.observation_state,'NO_EVENT');
  assert.match(renderCollector(m,{view:'sources'}),/POLLING OK/);assert.match(renderCollector(m,{view:'sources'}),/N\/A/);
  const unavailable={...m,source_lanes:[{...p,expected_poll_interval_ms:null,last_poll_records:null}]};
  assert.match(renderCollector(unavailable,{view:'sources'}),/Poll interval \/ records<\/dt><dd>— \/ —<\/dd>/);
  poll.worker_state='FAILED';f.write('trade-state/source-telemetry.json',n);assert.equal(f.model.build().source_lanes.find(l=>l.stream==='OPTION_STATE').state,'FAILED');
  poll.worker_state='RUNNING';f.write('trade-state/source-telemetry.json',n);
  f.advance(40000);n.observed_at=iso(NOW+40000);f.write('trade-state/source-telemetry.json',n);
  m=f.model.build();assert.equal(m.source_lanes.find(l=>l.stream==='OPTION_TRADE').state,'STALE');assert.equal(m.source_lanes.find(l=>l.stream==='OPTION_STATE').state,'POLLING_OK');
  f.advance(600000);n.observed_at=iso(NOW+640000);f.write('trade-state/source-telemetry.json',n);assert.equal(f.model.build().source_lanes.find(l=>l.stream==='OPTION_STATE').state,'STALE');
});

test('acknowledgment alone cannot make dense trades live; a new supervisor session resets rates',t=>{
  const f=fixture(t), n=native([{...lane(),received:0,persisted:0,last_received:null,last_persisted_record:null}]);n.started_at=iso(NOW);
  f.diag('binance-perp',[{utc:iso(NOW-5000),event_type:'WS_CLOSE'}]);
  f.write('trade-state/source-telemetry.json',n);assert.equal(f.model.build().source_lanes.find(l=>l.stream==='TRADE').state,'AWAITING_DATA');
  const freshSession=f.model.build().source_lanes.find(l=>l.stream==='TRADE');assert.equal(freshSession.persisted_record.timestamp,null);assert.equal(freshSession.last_disconnect,null);
  f.advance(5000);n.observed_at=iso(NOW+5000);n.lanes[0].received=10;n.lanes[0].last_received=iso(NOW+5000);f.write('trade-state/source-telemetry.json',n);
  assert.equal(f.model.build().source_lanes.find(l=>l.stream==='TRADE').receive_rate,2);
  f.advance(5000);n.observed_at=iso(NOW+10000);n.runtime_instance_id='session-2';n.lanes[0].received=30;f.write('trade-state/source-telemetry.json',n);
  assert.equal(f.model.build().source_lanes.find(l=>l.stream==='TRADE').receive_rate,null);
  n.lanes[0].last_disconnect=iso(NOW+9000);f.write('trade-state/source-telemetry.json',n);assert.notEqual(f.model.build().source_lanes.find(l=>l.stream==='TRADE').state,'LIVE');
});

test('invalid clocks, backlog and duplicate lane snapshots cannot affect health or source states',t=>{
  const f=fixture(t);
  for(const change of [n=>n.queue_rows=-1,n=>n.last_durable_write='invalid',n=>n.lanes[0].last_received='invalid',n=>n.lanes.push({...n.lanes[0]}),n=>n.lanes[0].connection='LIVE']) {
    const n=native([lane()]);change(n);f.write('trade-state/source-telemetry.json',n);
    const m=f.model.build();assert.equal(m.source_telemetry,null);assert.equal(m.source_lanes.find(l=>l.stream==='TRADE').state,'UNKNOWN');assert.equal(m.health.last_persisted_time,null);
  }
});

test('visible status explanations keep missing transport, write freshness and certification separate',t=>{
  const f=fixture(t);f.diag('deribit-option',[{utc:iso(NOW-1000),event_type:'POLL_COMPLETE',result:'COMPLETED'}]);
  const m=f.model.build(), before=JSON.stringify(m);
  m.alerts.push({severity:'CRITICAL',code:'CERTIFICATION_FAILED',message:'Retained producer failure'});
  const withFailure=JSON.stringify(m);
  for(const view of ['overview','sources']) {
    const html=renderCollector(m,{view});
    assert.equal((html.match(/aria-label="Status guide"/g)??[]).length,1);
    for(const text of ['Insufficient current evidence; not proof of health.','The producer does not emit this metric.','Successful scheduled polls, not continuous streaming.','past its freshness threshold','Metric does not apply','not yet finalized','Pre-instrumentation Collectors do not emit Trades connection or receive metrics.','Landed counts do not prove live reception.']) assert.ok(html.includes(text),text);
  }
  const overview=renderCollector(m);
  assert.match(overview,/No durable-write timestamp; accumulated counts cannot establish write freshness/);
  assert.match(overview,/Retained producer failure/);assert.match(overview,/does not clear retained certification failures/);
  assert.match(renderCollector(m,{view:'sources'}),/source-badge [^"]*">UNKNOWN<\/span>/);
  assert.equal(JSON.stringify(m),withFailure);
  m.source_telemetry={schema_version:'collector-source-telemetry-v1'};
  assert.doesNotMatch(renderCollector(m),/Pre-instrumentation Collectors/);
  assert.match(renderCollector(m,{disconnected:true}),/DISCONNECTED · retained values are stale/);
  assert.ok(before.includes('"persisted":10'));
});

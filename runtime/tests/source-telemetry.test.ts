import { expect, test } from 'vitest';
import { SourceTelemetry } from '../src/source-telemetry.js';
import type { FactualRecord, NormalizedPublicTrade } from '../src/types.js';
import { mkdtemp, mkdir, readFile, writeFile, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import path from 'node:path';
const at = '2026-10-10T19:00:00.000Z';
const fact = {schema_version:'workstation-normalized-public-trade-v1',venue:'binance',symbol:'BTCUSDT',received_time:at,available_time:at} as NormalizedPublicTrade;
test('receive and durable landing clocks/counters are independent; diagnostics preserve transport recovery',()=>{
  const t=new SourceTelemetry('run',[{venue:'binance',symbol:'BTCUSDT',stream:'TRADE'}],()=>Date.parse(at)+500);
  t.receive(fact);expect(t.lanes[0]).toMatchObject({received:1,persisted:0,last_received:at,last_durable_write:null,connection:'UNKNOWN'});
  t.diagnostic('binance',{event_type:'WS_OPEN',utc:at});expect(t.lanes[0]!.connection).toBe('CONNECTED');
  t.diagnostic('binance',{event_type:'WS_CLOSE',utc:at});t.diagnostic('binance',{event_type:'WS_RECONNECT_ATTEMPT',utc:at});
  expect(t.lanes[0]).toMatchObject({connection:'DISCONNECTED',reconnects:1,last_disconnect:at});
  t.landed([fact]);expect(t.lanes[0]).toMatchObject({persisted:1,last_durable_write:'2026-10-10T19:00:00.500Z',last_persisted_record:at,connection:'DISCONNECTED'});
  t.diagnostic('binance',{event_type:'SOURCE_RECOVERY',result:'RECOVERED',utc:at});expect(t.lanes[0]).toMatchObject({connection:'CONNECTED',last_recovery:at});
  t.diagnostic('binance',{event_type:'PRODUCER_EXIT',utc:at});expect(t.lanes[0]!.connection).toBe('DISCONNECTED');
});
test('poll success cannot connect option trades; polling errors remain separate and sanitized',()=>{
  const t=new SourceTelemetry('run',['OPTION_TRADE','OPTION_STATE','OPTION_INSTRUMENT'].map(stream=>({venue:'deribit',symbol:'BTC',stream})));
  t.diagnostic('deribit',{event_type:'POLL_COMPLETE',result:'COMPLETED',utc:at});
  expect(t.lanes[0]).toMatchObject({connection:'UNKNOWN',last_poll_success:null});expect(t.lanes[1]).toMatchObject({connection:'NOT_APPLICABLE',last_poll_success:null,reconnects:null});
  t.diagnostic('deribit',{event_type:'SOURCE_ERROR',cycle_id:'poll',utc:at,message:'password=private HTTP 502'});
  expect(t.lanes[0]!.last_error).toBeNull();expect(t.lanes[1]!.last_error?.scope).toBe('POLL');expect(JSON.stringify(t.snapshot('RUNNING',{}))).not.toContain('private');
  t.diagnostic('deribit',{event_type:'SOURCE_ERROR',utc:at,message:'socket failure'});
  expect(t.lanes[2]!.last_error?.scope).toBe('TRANSPORT_OR_SOURCE');
  expect(t.lanes[2]!.last_poll_error?.scope).toBe('POLL');
  t.diagnostic('deribit',{event_type:'SOURCE_RECOVERY',result:'RECOVERED',utc:at});
  expect(t.lanes[2]!.last_poll_error?.scope).toBe('POLL');
});
test('snapshot publication coalesces overlapping writes; monitoring failure never rejects capture',async()=>{
  const t=new SourceTelemetry('run',[]);let resolve!: (x:any)=>void, calls=0;
  const write=()=>{calls++;return new Promise<any>(r=>resolve=r);};
  const a=t.publish('unused','RUNNING',{},write),b=t.publish('unused','RUNNING',{},write);expect(a).toBe(b);expect(calls).toBe(1);resolve({});await a;
  await t.publish('unused','RUNNING',{},async()=>{throw Error('disk failure');});expect(t.telemetry_error).toContain('disk failure');
  let snapshot:any;await t.publish('unused','STOPPED',{},async(_p,s)=>{snapshot=s;return {sha256:'',bytes:0};});
  expect(snapshot.state).toBe('STOPPED');expect(snapshot.telemetry_error).toContain('disk failure');expect(t.telemetry_error).toBeNull();
});

test('poll records are per lane and snapshot; an empty lane never borrows a previous cycle or websocket lifecycle event',()=>{
  const t=new SourceTelemetry('run',['OPTION_STATE','OPTION_INSTRUMENT'].map(stream=>({venue:'deribit',symbol:'BTC',stream,expected_poll_interval_ms:300000})),()=>Date.parse(at),'supervisor-1');
  const rest={...fact,schema_version:'workstation-source-fact-v2',venue:'deribit',symbol:'BTC',source_family:'option_state',source:'rest',snapshot_id:'poll-1'} as FactualRecord;
  t.receive(rest);t.receive(rest);t.pollComplete('deribit','poll-1',at,2);
  expect(t.lanes[0]).toMatchObject({last_poll_records:2,last_poll_success:at,expected_poll_interval_ms:300000});
  expect(t.lanes[1]!.last_poll_records).toBe(0);
  t.receive({...rest,source_family:'option_instrument',source:'websocket',snapshot_id:'not-a-poll'} as FactualRecord);
  t.receive({...rest,source_family:'option_instrument',snapshot_id:'poll-2'} as FactualRecord);
  t.pollComplete('deribit','poll-2',at,1);expect(t.lanes.map(l=>l.last_poll_records)).toEqual([0,1]);
  expect(t.snapshot('RUNNING',{})).toMatchObject({runtime_instance_id:'supervisor-1',started_at:at});
  t.diagnostic('deribit',{event_type:'PRODUCER_EXIT',exit_code:9,utc:at});expect(t.lanes.every(l=>l.worker_state==='FAILED')).toBe(true);
  t.diagnostic('deribit',{event_type:'PRODUCER_STARTED',utc:at,attempt:2});expect(t.lanes.every(l=>l.worker_state==='RUNNING')).toBe(true);
});

test('transport open without subscription is insufficient; actual receive, acknowledged recovery and pong are separate evidence',()=>{
  const t=new SourceTelemetry('run',[{venue:'okx',symbol:'BTCUSDT',stream:'TRADE'}]);
  t.diagnostic('okx',{event_type:'WS_OPEN',utc:at});expect(t.lanes[0]!.connection).toBe('UNKNOWN');
  t.receive({...fact,venue:'okx',source:'websocket'});expect(t.lanes[0]).toMatchObject({connection:'CONNECTED',received:1,last_transport_observed:at});
  t.diagnostic('okx',{event_type:'WS_CLOSE',utc:'2026-10-10T18:59:59Z'});expect(t.lanes[0]!.connection).toBe('CONNECTED');
  t.diagnostic('okx',{event_type:'WS_CLOSE',utc:at});
  t.diagnostic('okx',{event_type:'WS_SUBSCRIBE_ACK',utc:'2026-10-10T19:00:01Z'});
  t.diagnostic('okx',{event_type:'WS_HEARTBEAT',utc:'2026-10-10T19:00:02Z'});
  expect(t.lanes[0]).toMatchObject({connection:'CONNECTED',last_received:at,received:1,last_recovery:'2026-10-10T19:00:01Z',last_transport_observed:'2026-10-10T19:00:02Z'});
});

test('unordered diagnostics, partial completions and delayed poll results never establish successful empty coverage',()=>{
  const t=new SourceTelemetry('run',['OPTION_STATE','OPTION_INSTRUMENT'].map(stream=>({venue:'deribit',symbol:'BTC',stream,expected_poll_interval_ms:300000})));
  const rest={...fact,schema_version:'workstation-source-fact-v2',venue:'deribit',symbol:'BTC',source_family:'option_state',source:'rest',snapshot_id:'poll'} as FactualRecord;
  t.diagnostic('deribit',{event_type:'POLL_COMPLETE',result:'COMPLETED',utc:at});
  t.pollComplete('deribit','poll',at,1);expect(t.lanes[1]!.last_poll_records).toBeNull();
  t.receive(rest);t.pollComplete('deribit','poll',at,2);expect(t.lanes[0]!.last_poll_success).toBeNull();
  t.pollComplete('deribit','poll',at,1);expect(t.lanes.map(l=>l.last_poll_records)).toEqual([1,0]);
  t.pollComplete('deribit','poll','2026-10-10T18:59:59Z',1);expect(t.lanes[0]!.last_poll_success).toBe(at);
  t.pollComplete('deribit','empty',at,0);expect(t.lanes[0]!.last_poll_records).toBe(1);
});

test('new worker attempts and poll recovery cannot borrow an older acknowledged transport',()=>{
  const t=new SourceTelemetry('run',[{venue:'deribit',symbol:'BTC',stream:'OPTION_TRADE'}]);
  t.diagnostic('deribit',{event_type:'WS_SUBSCRIBE_ACK',utc:at});
  t.diagnostic('deribit',{event_type:'PRODUCER_STARTED',attempt:2,utc:'2026-10-10T19:00:02Z'});
  t.diagnostic('deribit',{event_type:'WS_SUBSCRIBE_ACK',utc:'2026-10-10T19:00:01Z'});
  t.diagnostic('deribit',{event_type:'SOURCE_RECOVERY',cycle_id:'poll',result:'RECOVERED',utc:'2026-10-10T19:00:03Z'});
  expect(t.lanes[0]).toMatchObject({connection:'CONNECTING',worker_state:'RUNNING',last_received:null});
  t.diagnostic('deribit',{event_type:'SOURCE_RECOVERY',cycle_id:'socket',evidence:'CURRENT_CONNECTION_ACK_AND_TRADES',result:'RECOVERED',utc:'2026-10-10T19:00:04Z'});
  expect(t.lanes[0]!.connection).toBe('CONNECTED');
});

test('published producer snapshot reaches Dashboard and heartbeat without inventing durability or clearing failures',async()=>{
  const {createCollectorModel}=await import(new URL('../../dashboard/lib/collector-model.mjs',import.meta.url).href);
  const {validateHealth}=await import(new URL('../../monitoring/contract.mjs',import.meta.url).href);
  const root=await mkdtemp(path.join(tmpdir(),'producer-dashboard-')), runRoot=path.join(root,'run'), clock=Date.parse(at);
  const write=async(name:string,value:unknown)=>{const file=path.join(runRoot,name);await mkdir(path.dirname(file),{recursive:true});await writeFile(file,JSON.stringify(value));};
  try {
    await write('v2-run-contract.json',{schema_version:'microstructure-v2-run-contract-v1',run_id:'run',start_ms:clock-1000,end_ms:clock+60000,expected_segments:[{venue:'binance',instrument:'BTCUSDT',capability:'MBP_L2'}]});
    await write('l2-state/run/status.json',{updated_at:at,capture_state:'RUNNING',spool_rows:0,lanes:[{venue:'binance',symbol:'BTCUSDT',trust_state:'LIVE',last_event:clock,normalized_facts:1,persisted_facts:1}]});
    const file=path.join(runRoot,'trade-state/source-telemetry.json');await mkdir(path.dirname(file),{recursive:true});
    const t=new SourceTelemetry('run',[{venue:'binance',symbol:'BTCUSDT',stream:'TRADE'}],()=>clock,'roundtrip');
    const event={...fact,source:'websocket'} as NormalizedPublicTrade;t.receive(event);t.receive(event);t.landed([event]);
    await t.publish(file,'RUNNING',{queue_rows:1,queue_bytes:100,spool_rows:0,spool_bytes:0});
    const before=await readFile(file), model=createCollectorModel({runRoot,storageConfig:null,now:()=>clock});
    let m=model.build(), lane=m.source_lanes.find((l:any)=>l.stream==='TRADE');
    expect(lane).toMatchObject({state:'LIVE',captured:2,persisted:1,pending_records:1,count_scope:'SUPERVISOR_SESSION'});
    expect(m.persistence).toMatchObject({trade_queue_rows:1,raw_pending_records:1});expect(m.health.last_persisted_time).toBe(at);validateHealth(m.health);
    expect(await readFile(file)).toEqual(before);
    t.diagnostic('binance',{event_type:'PRODUCER_EXIT',exit_code:0,utc:at});
    t.diagnostic('binance',{event_type:'WORKER_COVERAGE_LOST',reason:'WORKER_FAILED',utc:at});
    await t.publish(file,'RUNNING',{queue_rows:1,queue_bytes:100,spool_rows:0,spool_bytes:0});
    m=model.build();lane=m.source_lanes.find((l:any)=>l.stream==='TRADE');
    expect(lane).toMatchObject({state:'FAILED',captured:2,persisted:1,pending_records:1});
    expect(m.source_lanes.find((l:any)=>l.stream==='L2')?.state).toBe('LIVE');validateHealth(m.health);
    t.write_failure={at,message:'landing interrupted'};await t.publish(file,'FAILED',{queue_rows:1});
    await write('v2-acquisition-terminal.json',{schema_version:'v2-acquisition-terminal-v1',run_id:'run',result:'FAIL'});
    m=model.build();expect(m.active_run).toBeNull();expect(m.service_state).toBe('STOPPED');expect(m.current_alerts).toHaveLength(0);
    expect(m.historical_alerts.some((a:any)=>a.code==='RAW_PERSISTENCE_FAILED' && a.severity==='CRITICAL')).toBe(true);validateHealth(m.health);
  } finally {expect(path.dirname(path.resolve(root))).toBe(path.resolve(tmpdir()));await rm(root,{recursive:true,force:true});}
});

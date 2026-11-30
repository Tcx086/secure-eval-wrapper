import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdtempSync, mkdirSync, readFileSync, writeFileSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join, dirname, resolve } from 'node:path';
import { createCollectorModel } from '../lib/collector-model.mjs';
import { createCollectorServer, collectorArguments } from '../collector-server.mjs';
import { createRunHistory } from '../lib/collector-history.mjs';
import { sampleStorage, createStorageObservation } from '../lib/collector-storage.mjs';
import { renderCollector, diskSize } from '../public/collector-app.js';
import { collectorFixture, writer, NOW } from './split-fixtures.mjs';
import { validateHealth } from '../../monitoring/contract.mjs';

function fixture(t, scenario = 'healthy') {
  const root = mkdtempSync(join(tmpdir(), 'collector-operations-'));
  t.after(() => { assert.equal(dirname(resolve(root)), resolve(tmpdir())); rmSync(root, { recursive:true, force:true }); });
  const runRoot = join(root,'runs','selected');
  const native = collectorFixture(runRoot,scenario);
  return { root, runRoot, native, write:writer(runRoot), options:{ runRoot, publicationRoot:native.publicationRoot, storageConfig:null, now:()=>NOW } };
}

test('stopped failed evidence stays immutable and critical while current metrics are STOPPED', t => {
  const f=fixture(t), report={end:new Date(NOW-86400000).toISOString(),result:'FAIL',readiness_result:'FAIL',capture_result:'FAIL'};
  f.write('combined-report.json',report);
  f.write('certification-worker/status.json',{schema_version:'v2-certification-worker-status-v2',failure:'Native 24H certification failed',durable_failed:1});
  const before=readFileSync(join(f.runRoot,'combined-report.json'));
  const builder=createCollectorModel(f.options), m=builder.build(); builder.build();
  assert.equal(m.service_state,'STOPPED'); assert.equal(m.overall_state,'STOPPED'); assert.equal(m.active_run,null);
  assert.equal(m.last_run.readiness_result,'FAIL'); assert.equal(m.current_alerts.length,0);
  assert.ok(m.historical_alerts.some(a=>a.code==='CERTIFICATION_FAILED' && a.severity==='CRITICAL'));
  assert.equal(m.freshness.persistence.state,'STOPPED'); assert.equal(m.freshness.persistence.timestamp,null);
  assert.equal(m.freshness.persistence.observed_state,'UNKNOWN'); assert.equal(m.data_state,'STOPPED');
  assert.equal(m.throughput.rows_per_second,null); assert.ok(m.source_lanes.every(l=>l.state==='STOPPED' && l.receive_rate===null));
  assert.equal(m.health.run_id,null); validateHealth(m.health);
  const html=renderCollector(m);
  for (const title of ['Current Host Status','Active Run','Last Run','None · Collector stopped']) assert.ok(html.includes(title),title);
  assert.ok(!html.includes('Historical Run Failures'));
  assert.match(renderCollector(m,{view:'diagnostics'}),/Historical Run Failures/);
  assert.match(renderCollector(m,{view:'diagnostics'}),/Native 24H certification failed/);
  assert.deepEqual(readFileSync(join(f.runRoot,'combined-report.json')),before);
});

test('stop without final certification is UNKNOWN, missing live instrumentation is not healthy', t => {
  const f=fixture(t), lifecycleRoot=join(f.root,'lifecycle'), write=writer(lifecycleRoot);
  write('dispatch.json',{run_id:f.native.contract.run_id}); write('lifecycle.json',{status:'STOPPED',at:new Date(NOW).toISOString()});
  const m=createCollectorModel({...f.options,lifecycleRoot}).build();
  assert.equal(m.service_state,'STOPPED'); assert.equal(m.active_run,null); assert.equal(m.run.readiness_result,null);
  assert.equal(m.last_run.status,'STOPPED'); assert.equal(m.last_run.recorded_status,'RUNNING');
  assert.match(renderCollector(m),/UNKNOWN · no final certification result/);
  assert.equal(m.storage.available_bytes,null); assert.equal(m.storage.state,'UNKNOWN');
  assert.equal(m.clock.current_state,'UNKNOWN'); assert.equal(m.machine.cpu,'NOT_REPORTED');
});

test('storage identity configuration is Dashboard-only and never inferred from Collector runtime config', t => {
  const f=fixture(t), names=['COLLECTOR_CONFIG','DASHBOARD_STORAGE_CONFIG'];
  const saved=Object.fromEntries(names.map(name=>[name,process.env[name]]));
  t.after(()=>{for(const name of names) if(saved[name]===undefined) delete process.env[name]; else process.env[name]=saved[name];});
  process.env.COLLECTOR_CONFIG=join(f.root,'collector.json'); delete process.env.DASHBOARD_STORAGE_CONFIG;
  writer(f.root)('collector.json',{hot_root:'/hot',hot_uuid:'fixture-uuid',hot_fstype:'ext4'});
  const m=createCollectorModel({...f.options,storageConfig:undefined}).build();
  assert.equal(m.storage.reason,'STORAGE_IDENTITY_NOT_CONFIGURED');assert.equal(m.storage.total_bytes,null);
  assert.ok(!m.current_alerts.some(a=>a.code==='STORAGE_UNVERIFIED'));
  process.env.DASHBOARD_STORAGE_CONFIG=join(f.root,'missing-dashboard-identity.json');
  assert.ok(createCollectorModel({...f.options,storageConfig:undefined}).build().current_alerts.some(a=>a.code==='STORAGE_UNVERIFIED'));
});

test('nonterminal lifecycle and mismatched terminal never stop an observed active run', t => {
  const f=fixture(t), lifecycleRoot=join(f.root,'lifecycle'), write=writer(lifecycleRoot);
  write('dispatch.json',{run_id:f.native.contract.run_id}); write('lifecycle.json',{status:'RUNNING'});
  f.write('v2-acquisition-terminal.json',{schema_version:'v2-acquisition-terminal-v1',run_id:'other',result:'FAIL'});
  const m=createCollectorModel({...f.options,lifecycleRoot}).build();
  assert.equal(m.service_state,'ONLINE'); assert.equal(m.active_run.run_id,f.native.contract.run_id);
  assert.ok(!m.alerts.some(a=>a.code==='TERMINAL_FAILED')); validateHealth(m.health);
});

test('new active run retains previous failed run in Last Run and bounded history', t => {
  const f=fixture(t), previous=join(f.root,'runs','previous'), old=collectorFixture(previous), write=writer(previous);
  write('run-contract.json',{...old.contract,run_id:'previous-failed'});
  write('combined-report.json',{run_id:'previous-failed',end:new Date(NOW-600000).toISOString(),result:'FAIL',readiness_result:'FAIL',readiness_blockers:['UNSAFE <sample>']});
  const m=createCollectorModel(f.options).build();
  assert.equal(m.active_run.run_id,f.native.contract.run_id); assert.equal(m.last_run.run_id,'previous-failed');
  assert.ok(m.historical_alerts.some(a=>a.run_id==='previous-failed' && a.severity==='CRITICAL'));
  assert.ok(!m.current_alerts.some(a=>a.run_id==='previous-failed'));
  assert.ok(!renderCollector(m).includes('UNSAFE &lt;sample&gt;'));
  assert.match(renderCollector(m,{view:'diagnostics'}),/UNSAFE &lt;sample&gt;/); assert.equal(m.overall_state,'HEALTHY');
});

test('host warning remains current after run stops; disconnected UI does not claim a live run', t => {
  const f=fixture(t), hostHealthRoot=join(f.root,'host');
  f.write('combined-report.json',{end:new Date(NOW).toISOString(),result:'FAIL'});
  writer(hostHealthRoot)('health.json',{at:new Date(NOW).toISOString(),result:'FAIL',failures:['fixture storage fault']});
  const m=createCollectorModel({...f.options,hostHealthRoot}).build();
  assert.equal(m.overall_state,'DEGRADED'); assert.ok(m.current_alerts.some(a=>a.code==='HOST_STORAGE_FAILED'));
  assert.ok(!m.historical_alerts.some(a=>a.code==='HOST_STORAGE_FAILED'));
  const html=renderCollector(m,{disconnected:true}); assert.match(html,/UNKNOWN · Dashboard disconnected/);
});

const config={hot_root:'/hot',hot_uuid:'fixture-uuid',hot_fstype:'ext4'};
function storageIO(overrides={}) {
  let calls=0;
  return { get calls(){return calls;}, realpathSync:x=>x,
    readFileSync:()=> '42 1 8:1 / /hot rw - ext4 /dev/nvme0n1 rw\n',
    statSync:path=>path.startsWith('/dev/') ? {isBlockDevice:()=>true,rdev:7} : {dev:7},
    statfsSync:()=>{calls++;return {blocks:1000,bfree:250,bavail:200,bsize:1024**3};}, ...overrides };
}
test('filesystem capacity verifies exact mount and UUID device before statfs; units and reserves are precise', () => {
  const io=storageIO(), s=sampleStorage(config,io);
  assert.equal(io.calls,1); assert.equal(s.total_bytes,1000*1024**3); assert.equal(s.used_bytes,750*1024**3);
  assert.equal(s.available_bytes,200*1024**3); assert.equal(s.reserved_bytes,50*1024**3); assert.equal(s.utilization_percent,75);
  assert.equal(diskSize(1024**4),'1024.00 GiB · 1.100 TB · 1.000 TiB');
  const missing=storageIO({readFileSync:()=> '1 0 8:2 / / rw - ext4 /dev/root rw\n'});
  assert.throws(()=>sampleStorage(config,missing),/HOT_MOUNT_NOT_FOUND/); assert.equal(missing.calls,0);
  assert.throws(()=>sampleStorage(config,storageIO({statSync:()=>({isBlockDevice:()=>true,rdev:8,dev:7})})),/IDENTITY_MISMATCH/);
  assert.throws(()=>sampleStorage({...config,hot_root:'/'},storageIO()),/INVALID_HOT_MOUNT_PATH/);
  assert.throws(()=>sampleStorage(config,storageIO({realpathSync:()=>'/elsewhere'})),/INVALID_HOT_MOUNT_PATH/);
  assert.throws(()=>sampleStorage(config,storageIO({readFileSync:()=> '42 1 8:1 / /hot rw - xfs /dev/nvme0n1 rw\n'})),/IDENTITY_MISMATCH/);
  assert.throws(()=>sampleStorage(config,storageIO({statfsSync:()=>({blocks:100,bfree:110,bavail:110,bsize:4096})})),/INVALID_FILESYSTEM_CAPACITY/);
  let reads=0;
  assert.throws(()=>sampleStorage(config,storageIO({readFileSync:()=> `${++reads} 1 8:1 / /hot rw - ext4 /dev/nvme0n1 rw\n`})),/HOT_MOUNT_CHANGED/);
});

test('storage cache, matched sensor and measured 24h growth never fabricate missing readings', () => {
  let calls=0, used=10, identity='first';
  const storage=createStorageObservation(()=>{calls++;return {identity,used_bytes:used,total_bytes:100,available_bytes:90};});
  const host={at:new Date(NOW).toISOString(),mount:{uuid:config.hot_uuid,fstype:'ext4'},devices:[{name:'lexar',temperature_c:45.5}]};
  let s=storage(config,host,NOW); assert.equal(s.growth_24h_bytes,null); assert.equal(s.temperature_c,45.5);
  storage(config,host,NOW+1000); assert.equal(calls,1);
  used=14; s=storage(config,host,NOW+86400000); assert.equal(s.growth_24h_bytes,4); assert.equal(s.temperature_c,null);
  used=5; s=storage(config,host,NOW+86430000); assert.equal(s.growth_24h_bytes,-5);
  identity='replacement'; s=storage(config,host,NOW+86460000); assert.equal(s.growth_24h_bytes,null);
  assert.equal(storage({...config,hot_uuid:'wrong'},host,NOW+86460000).temperature_c,null);
  assert.equal(s.factual_root_usage,null); assert.equal(s.staging_root_usage,null); assert.equal(s.publication_root_usage,null);
  const failed=createStorageObservation(()=>{throw Error('HOT_MOUNT_NOT_FOUND');});
  assert.equal(failed(config,host,NOW).available_bytes,null);
});

test('history limit is explicit and cached, never silently treated as a complete archive', t => {
  const f=fixture(t), history=createRunHistory(), path=join(f.root,'many'); mkdirSync(path);
  for(let i=0;i<513;i++) writeFileSync(join(path,String(i)),'');
  const h=history(path,NOW); assert.equal(h.state,'UNKNOWN'); assert.equal(h.note,'HISTORY_DIRECTORY_LIMIT');
  assert.equal(history(path,NOW+1000),h);
});

test('Collector-only HTTP smoke keeps five views, read-only routes and health contract', async t => {
  const f=fixture(t), server=createCollectorServer(f.options);
  await new Promise(r=>server.listen(0,'127.0.0.1',r)); t.after(()=>new Promise(r=>server.close(r)));
  const url=`http://127.0.0.1:${server.address().port}`;
  const response=await fetch(url+'/api/collector'), m=await response.json(); assert.equal(response.status,200);
  for(const view of ['overview','sources','mce','host','diagnostics']) {
    const html=renderCollector(m,{view}); assert.equal((html.match(/data-view=/g)??[]).length,5); assert.match(html,/Status guide/);
  }
  for(const path of ['/','/app.js','/ui.js','/collector.css']) assert.equal((await fetch(url+path)).status,200);
  validateHealth(await (await fetch(url+'/api/collector/health')).json());
  assert.equal((await fetch(url+'/api/collector',{method:'POST'})).status,405);
  assert.equal(collectorArguments(['--storage-config','example.json']).storageConfig,'example.json');
});

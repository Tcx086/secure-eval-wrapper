import test from 'node:test';
import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { mkdtempSync, rmSync, readFileSync } from 'node:fs';
import { join } from 'node:path';
import { tmpdir } from 'node:os';
import { hourlyFixture, NOW } from './hourly-fixtures.mjs';
import { projectAuditRecovery } from '../lib/audit-recovery.mjs';
import { createCollectorModel } from '../lib/collector-model.mjs';
import { renderCollector } from '../public/collector-app.js';
const verifier = 'a'.repeat(40), cause = 'ValueError: published segment integrity inventory bound exceeded';
const hash = value => createHash('sha256').update(JSON.stringify(value, (_k,v) => v && typeof v === 'object' && !Array.isArray(v) ? Object.fromEntries(Object.keys(v).sort().map(k=>[k,v[k]])) : v)).digest('hex');
const signed = receipt => { const {receipt_hash,...value}=receipt; return {...value, receipt_hash:hash(value)}; };
function fixture(t) {
 const root=mkdtempSync(join(tmpdir(),'audit-recovery-ui-'));t.after(()=>rmSync(root,{recursive:true,force:true}));
 const f=hourlyFixture(root);f.contract.commit_sha='b'.repeat(40);f.contract.contract_hash='c'.repeat(64);
 const e=f.entries[16];e.state='FAILED';e.reason=cause;e.first_failure=cause;e.state_hash='d'.repeat(64);delete e.certificate_hash;f.save();
 const receipt=signed({schema_version:'v2-post-seal-audit-recovery-v1',state:'VERIFIED',run_id:f.contract.run_id,
  contract_hash:f.contract.contract_hash,acquisition_commit:f.contract.commit_sha,verifier_commit:verifier,completed_at:new Date(NOW).toISOString(),
  audit:{mode:'ALL_REFERENCED_BYTES',inventory_hash:'e'.repeat(64),certificates:16,bytes:999},
  recovered:[{id:e.id,identity:e.job.identity,worker_state_hash:e.state_hash,failure_hash:'f'.repeat(64),certificate_hash:'1'.repeat(64),state:'AUDIT_RECOVERED'}]});
 return {root,f,e,receipt};
}
test('only a complete, pinned receipt matching the exact failed state can recover its historical snapshot',t=>{
 const {f,receipt,e}=fixture(t);assert.equal(projectAuditRecovery(f.contract,f.entries,receipt,NOW,verifier).count,1);
 for(const mutate of [r=>r.audit.mode='QUANTUM',r=>r.recovered[0].worker_state_hash='0'.repeat(64),r=>r.acquisition_commit='0'.repeat(40),r=>r.recovered.push(r.recovered[0]),r=>r.state='BLOCKED']){
  const r=structuredClone(receipt);mutate(r);assert.equal(projectAuditRecovery(f.contract,f.entries,signed(r),NOW,verifier).count,0);
 }
 const historical=projectAuditRecovery(f.contract,f.entries,receipt,NOW+30*86400000,verifier);
 assert.equal(historical.count,1);assert.equal(historical.scope,'HISTORICAL_SNAPSHOT');
 assert.equal(historical.age_ms,30*86400000);assert.equal(historical.current_bytes_reverified,false);
 assert.equal(historical.completed_at,receipt.completed_at);
 assert.equal(projectAuditRecovery(f.contract,f.entries,receipt,NOW-1,verifier).count,0);
 const invalidTime=signed({...receipt,completed_at:'invalid'});
 assert.equal(projectAuditRecovery(f.contract,f.entries,invalidTime,NOW,verifier).count,0);
 assert.equal(projectAuditRecovery(f.contract,f.entries,receipt,NOW,'0'.repeat(40)).count,0);
 e.reason='ValueError: genuine coverage failure';assert.equal(projectAuditRecovery(f.contract,f.entries,receipt,NOW,verifier).count,0);
});
test('model reports recovered PASS and retains original FAILED proof, counters and run outcome',t=>{
 const {root,f,e,receipt}=fixture(t);f.write('audit/status.json',receipt);
 const state=join(root,`certification-worker/states/${e.id}.json`),before=readFileSync(state);
 const m=createCollectorModel({runRoot:root,auditRecoveryRoot:join(root,'audit'),auditRecoveryVerifier:verifier,now:()=>NOW}).build();
 assert.equal(m.certification.hourly.full_hours.passed,1);assert.equal(m.certification.hourly.full_hours.recovered_segments,1);
 assert.equal(m.certification.native_hourly.full_hours.failed,1);assert.equal(m.certification.failed,1);assert.equal(m.certification.state,'FAILED');
 assert.equal(m.certification.hourly.hours[1].findings[0].state,'FAILED');assert.equal(m.run.capture_result,'PENDING');
 assert.deepEqual(readFileSync(state),before);
 const html=renderCollector(m);assert.match(html,/1 recovered by full audit/);assert.match(html,/Independent audit recovery: VERIFIED/);assert.match(html,/Historical verification at/);assert.match(html,/current file bytes are not rechecked/);assert.match(html,/Retained native failure/);
 assert.doesNotMatch(renderCollector(m,{disconnected:true}),/1 recovered by full audit|Independent audit recovery: VERIFIED/);
});
test('invalid receipt falls back to native FAIL without suppressing findings',t=>{
 const {root,f,receipt}=fixture(t);receipt.receipt_hash='0'.repeat(64);f.write('audit/status.json',receipt);
 const m=createCollectorModel({runRoot:root,auditRecoveryRoot:join(root,'audit'),auditRecoveryVerifier:verifier,now:()=>NOW}).build();
 assert.equal(m.certification.hourly.full_hours.failed,1);assert.equal(m.certification.audit_recovery.count,0);
});

test('aged historical evidence still rejects tampering, wrong binding and a failed later audit',t=>{
 const {f,receipt}=fixture(t),later=NOW+30*86400000;
 for(const mutate of [r=>r.audit.inventory_hash='invalid',r=>r.contract_hash='0'.repeat(64),
  r=>r.run_id='another-run',r=>r.recovered[0].worker_state_hash='0'.repeat(64),
  r=>r.recovered[0].identity.instrument='another-instrument',r=>r.state='BLOCKED']){
  const r=structuredClone(receipt);mutate(r);assert.equal(projectAuditRecovery(f.contract,f.entries,signed(r),later,verifier).count,0);
 }
 const modified=structuredClone(receipt);modified.audit.bytes++;
 assert.equal(projectAuditRecovery(f.contract,f.entries,modified,later,verifier).count,0);
});

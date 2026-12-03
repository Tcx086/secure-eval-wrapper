import test from 'node:test';
import assert from 'node:assert/strict';
import {mkdtempSync, mkdirSync, writeFileSync, rmSync} from 'node:fs';
import {join} from 'node:path';
import {tmpdir} from 'node:os';
import {createHash} from 'node:crypto';
import {createResearchModel} from '../lib/research-model.mjs';
import {renderResearch} from '../public/research-app.js';

test('event backtests check pinned bytes and display their bounded execution status', t => {
  const root=mkdtempSync(join(tmpdir(),'offline-research-'));
  t.after(()=>rmSync(root,{recursive:true,force:true}));
  mkdirSync(join(root,'example','baseline'),{recursive:true});
  const write=(name,value)=>{const text=JSON.stringify(value);writeFileSync(join(root,name),text);return createHash('sha256').update(text).digest('hex');};
  const manifest_sha256=write('example/manifest.json',{run_id:'example',run_type:'event-backtest',final_run_status:'COMPLETE',labels:['SYNTHETIC_EXECUTION_ONLY']});
  const metrics_sha256=write('example/baseline/metrics.json',{combined:{ending_equity:101}});
  write('dashboard-index.json',{schema_version:'research-dashboard-index-v1',entries:[{kind:'event-backtest',id:'example',path:'example',manifest_sha256,metrics_sha256}]});
  const model=createResearchModel({researchRoot:root}).build();
  assert.equal(model.backtests.length,1);
  assert.match(renderResearch(model),/SYNTHETIC_EXECUTION_ONLY/);
  write('example/baseline/metrics.json',{combined:{ending_equity:999}});
  const changed=createResearchModel({researchRoot:root}).build();
  assert.equal(changed.backtests.length,0);
  assert.ok(JSON.stringify(changed.issues).includes('BACKTEST_SCHEMA_OR_DIGEST'));
});

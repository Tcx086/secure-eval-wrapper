import path from 'node:path';
import {pathToFileURL} from 'node:url';
import {readFile,writeFile} from 'node:fs/promises';
import {setTimeout as delay} from 'node:timers/promises';
const [repo,python,root,hourText]=process.argv.slice(2),hour=Number(hourText);
const staged=JSON.parse(await readFile(path.join(root,'staged.json'),'utf8'));
if(staged.hour!==hour)throw Error('requires an independently staged preserved hour');
await writeFile(path.join(root,'capacity-started.json'),JSON.stringify({hour,started:new Date().toISOString()}),{flag:'wx'});
const load=name=>import(pathToFileURL(path.join(repo,'runtime','dist','src',name+'.js')));
const {prepareClosedHour,HOUR_PREPARATION_BUDGET_MS,PREPARATION_CHILD_TIMEOUT_MS}=await load('v2-preparation');
const {V2FrontierWorker}=await load('v2-frontier-worker');
const {PythonBridge}=await load('python-bridge');
const {ProcessOwner}=await load('process-owner');
if(HOUR_PREPARATION_BUDGET_MS!==600000||PREPARATION_CHILD_TIMEOUT_MS!==120000)throw Error('budget changed');
const owner=new ProcessOwner('offline-production-capacity');
const bridge=new PythonBridge({paths:{backtest_root:path.join(repo,'backtest'),python_path:python}},owner,{directory:path.join(root,'diagnostics'),run_id:path.basename(root)});
const worker=new V2FrontierWorker(bridge,root);
const chronology=JSON.parse(await readFile(path.join(root,'chronology.json'),'utf8'));
const replayStart=performance.now();let maxQueue=0;const enqueue=[];
for(const ref of chronology){
  while(worker.metrics.queue_depth>=128){if(worker.status.state==='FAILED')throw Error(JSON.stringify(worker.metrics));await delay(5);}
  const tick=performance.now();if(!worker.enqueue(ref))throw Error('unexpected dropped hint');enqueue.push(performance.now()-tick);
  maxQueue=Math.max(maxQueue,worker.metrics.queue_depth);
}
while(worker.metrics.queue_depth){if(worker.status.state==='FAILED')throw Error(JSON.stringify(worker.metrics));await delay(5);}
await worker.stop();
enqueue.sort((a,b)=>a-b);
const live={wall_s:(performance.now()-replayStart)/1000,events:chronology.length,max_queue:maxQueue,enqueue_p50_ms:enqueue[Math.floor(enqueue.length*.5)],enqueue_p95_ms:enqueue[Math.floor(enqueue.length*.95)],enqueue_max_ms:enqueue.at(-1),status:worker.metrics};
await writeFile(path.join(root,'live.json'),JSON.stringify(live,null,2));
const native=bridge.runModule.bind(bridge),turns=[];
let start=performance.now(),result,error;
// Observation only: no child/module substitution, budget override or parallelism.
bridge.runModule=async(...args)=>{
  const elapsed=(performance.now()-start)/1000;
  const turn={turn:turns.length,start_elapsed_s:elapsed,remaining_parent_s:(args[5].deadline_monotonic_ms-performance.now())/1000,required_reserve_s:121};
  turns.push(turn);
  try{const value=await native(...args);turn.state=value.state;return value;}
  finally{turn.wall_s=(performance.now()-start)/1000-elapsed;}
};
try{result=await prepareClosedHour(bridge,root,path.join(root,'hours',hourText,'plan.json'),hour,op=>op());}
catch(e){error=String(e);}
finally{owner.stopAllOwned();}
const wall=(performance.now()-start)/1000;
const summary={hour,wall_s:wall,completed:result?.state==='COMPLETED',jobs:result?.jobs.length??0,failures:result?.failures??[],error:error??null,turns,live,parent_s:600,child_s:120,reserve_s:121};
await writeFile(path.join(root,'e2e.json'),JSON.stringify(summary,null,2));
console.log(JSON.stringify(summary));process.exitCode=error?1:0;

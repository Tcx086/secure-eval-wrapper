"""Read-only live observations after guarded native operational finalization."""
import datetime,hashlib,json,math,os,subprocess,sys,time
from pathlib import Path
from prepare import HERE,production_snapshot,write
from guard import cooldown_summary


def report_failure(kind, error, traceback):
 try:
  write(globals().get('ev',HERE)/'report-failure.json',dict(assessment='FAIL',classification='REPORT_EVIDENCE_FAILED',error=str(error),exception=kind.__name__,scope='operational evidence only; native receipts retain authority'))
 finally:
  sys.__excepthook__(kind,error,traceback)

sys.excepthook=report_failure

info=json.loads((HERE/'prepared.json').read_text());base=Path(info['base']);ev=Path(info['evidence']);config=json.loads((base/'collector.json').read_text());root=Path(config['factual_root'])/config['run_id']
def props(u):return dict(x.split('=',1) for x in subprocess.check_output(['systemctl','show',u,'-p','ActiveState,MainPID,ControlPID,ControlGroup,ExecMainStartTimestampMonotonic,ExecMainExitTimestampMonotonic,NRestarts,Result,UnitFileState,ExecStopPost'],text=True).splitlines())
state=props(info['target']);guard=props(info['guard']);prod=props('microstructure-collector.service')
assert state['MainPID']==state['ControlPID']==guard['MainPID']==guard['ControlPID']=='0' and not state['ControlGroup'] and not guard['ControlGroup']
assert prod['ActiveState']=='inactive' and prod['UnitFileState']=='disabled' and production_snapshot()==info['production_before']
inventory=json.loads((ev/'worker-inventory.json').read_text());assert all(not Path('/proc',p).exists() for p in inventory)
finalizer=json.loads((ev/'finalizer.json').read_text()) if (ev/'finalizer.json').exists() else dict(returncode=None,classification='NATIVE_FINALIZER_OR_RECEIPT_FAILED',systemd_exec_stop_post=state['ExecStopPost'])
start=int(state['ExecMainStartTimestampMonotonic'])/1e6;end=int(state['ExecMainExitTimestampMonotonic'])/1e6;duration=end-start
rows=[json.loads(x) for x in (ev/'guard.jsonl').read_text().splitlines()]
monitoring_end=int(guard['ExecMainExitTimestampMonotonic'])/1e6
samples=[x for x in rows if x['event']=='SAMPLE' and start<=x['monotonic']<=monitoring_end]
temp=[max(x['cpu_c'].values()) for x in rows if 'cpu_c' in x and start<=x['monotonic']<=monitoring_end]
powers=[x for x in samples if x['power_w'] is not None]
gaps=[b['monotonic']-a['monotonic'] for a,b in zip(samples,samples[1:]) if b['monotonic']-a['monotonic']>2.5]
power_average=sum(x['power_w']*x['interval_s'] for x in powers)/sum(x['interval_s'] for x in powers)
clean=next((r['monotonic'] for r in rows if r['event']=='TARGET_CLEAN'),None)
cooling=cooldown_summary(rows,start,clean,monitoring_end)
write(ev/'cooldown.json',cooling)
throttle={c:{k:v-samples[0]['throttle'][c][k] for k,v in x.items()} for c,x in samples[-1]['throttle'].items()}
snapshots=[json.loads(x) for x in (ev/'native-snapshots.jsonl').read_text().splitlines()]
raws=[x for x in snapshots if x['source'].get('raw',{}).get('lanes')];l2s=[x for x in snapshots if x['source'].get('l2',{}).get('lanes')]
lanes=[]
for family,frames,rkey,pkey in [('RAW',raws,'received','persisted'),('L2',l2s,'received_frames','persisted_facts')]:
 if not frames:continue
 first,last=frames[0],frames[-1];window=last['monotonic']-first['monotonic']
 baseline={(x['venue'],x['symbol'],x.get('stream','L2')):x for x in first['source'][family.lower()]['lanes']}
 for lane in last['source'][family.lower()]['lanes']:
  key=(lane['venue'],lane['symbol'],lane.get('stream','L2'));b=baseline.get(key,{})
  observations=[l for f in frames for l in f['source'][family.lower()]['lanes'] if (l['venue'],l['symbol'],l.get('stream','L2'))==key]
  lanes.append(dict(family=family,venue=key[0],symbol=key[1],stream=key[2],received=lane.get(rkey),durably_persisted=lane.get(pkey),
    average_receive_rate_per_second=(lane.get(rkey,0)-b.get(rkey,0))/window if window else None,
    first_observation=first['at'],last_observation=last['at'],last_health=lane.get('health'),observed_down=any(x.get('health')=='DOWN' for x in observations),
    reconnects=lane.get('reconnects'),worker_state=lane.get('worker_state'),last_error=lane.get('last_error')))
errors=[];worker_exits=[]
for name in ('collector.stdout.log','collector.stderr.log'):
 p=ev/name
 for line in p.read_text(errors='replace').splitlines():
  if 'WORKER_TERMINAL_FAILURE' in line or 'L2_WORKER_EARLY_EXIT' in line or 'BACKPRESSURE_ABORT' in line:errors.append(line[:2000])
  if 'WS_WORKER_EXIT' in line or 'PRODUCER_EXIT' in line or 'L2_WORKER_EXIT' in line:worker_exits.append(line[:2000])
failure_receipts=[]
for p in (root/'producer-failures').glob('*.json'):failure_receipts.append(dict(path=str(p),content=json.loads(p.read_text())))
operational=[]
for pattern in ('*/lifecycle.json','*/external-terminal.json','*/storage-health.json'):
 for p in Path(config['runtime_root']).glob(pattern):operational.append(dict(path=str(p),content=json.loads(p.read_text())))
native={}
for name in ('v2-run-certificate.json','v2-acquisition-terminal.json','terminal-failure.json'):
 p=root/name
 if p.exists():native[name]=json.loads(p.read_text())
reconciliation=dict(result='FAIL')
final_raw={};final_l2={}
try:
 final_raw=json.loads((root/'trade-state/source-telemetry.json').read_text())
 final_l2=json.loads((root/'l2-state'/info['run_id']/'status.json').read_text())
 received=sum(x['received'] for x in final_raw['lanes']); durable=sum(x['persisted'] for x in final_raw['lanes'])
 reconciliation.update(received=received,durable_acknowledgments=durable,remaining_queue=final_raw['queue_rows'],remaining_raw_spool=final_raw['spool_rows'],remaining_l2_spool=final_l2['spool_rows'])
 receipts=[json.loads(p.read_text()) for p in (root/'raw-receipts').glob('*.json')]
 files=[f for r in receipts for f in r['landing']['files']]
 reconciliation.update(receipt_rows=sum(r['landing']['rows_written'] for r in receipts),receipt_files=len(files),landed_bytes_verified=0)
 assert receipts and all(r['schema_version']=='v2-raw-landing-receipt-v1' and r['dataset_root']=='raw-data' for r in receipts)
 assert len({r['landing']['spool_batch_id'] for r in receipts})==len(receipts)
 assert all(r['landing']['rows_written']==sum(f['row_count'] for f in r['landing']['files']) for r in receipts)
 assert len({f['relative_path'] for f in files})==len(files)
 landed_bytes=0
 for f in files:
  p=(root/'raw-data'/f['relative_path']).resolve()
  assert p.is_relative_to((root/'raw-data').resolve()) and p.suffix=='.parquet'
  assert p.stat().st_size==f['byte_size'] and hashlib.sha256(p.read_bytes()).hexdigest()==f['sha256']
  landed_bytes+=p.stat().st_size
  reconciliation['landed_bytes_verified']=landed_bytes
 assert {p.resolve() for p in (root/'raw-data').rglob('*.parquet')}=={(root/'raw-data'/f['relative_path']).resolve() for f in files}
 verified=subprocess.run([config['python'],'-B','-m','backtest.discovery.data.continuous_trade_spool','verify-capture-files','--landing-root',str(root/'raw-data'),*[a for f in files for a in ('--relative-path',f['relative_path'])]],cwd='/opt/microstructure-candidates/'+config['expected_commit'],capture_output=True,text=True,timeout=30,check=True)
 verification=json.loads(verified.stdout)
 assert received==durable==sum(r['landing']['rows_written'] for r in receipts)==verification['verified_rows']
 assert verification['verified_files']==len(files) and final_raw['state']=='STOPPED'
 assert final_raw['queue_rows']==final_raw['spool_rows']==final_l2['spool_rows']==0
 assert not list((root/'trade-state/raw-spool-v1/pending').iterdir()) and not final_raw['write_failure'] and not final_raw['telemetry_error']
 reconciliation=dict(result='PASS',received=received,durable_acknowledgments=durable,receipt_rows=verification['verified_rows'],landed_bytes=landed_bytes,verified_files=len(files),remaining_queue=0,remaining_raw_spool=0,remaining_l2_spool=0)
except (AssertionError,OSError,ValueError,KeyError,subprocess.SubprocessError) as error:
 reconciliation.update(reason=str(error) or 'RECORDS_RECEIPTS_BYTES_OR_BACKLOG_MISMATCH')
write(ev/'reconciliation.json',reconciliation)
cleanup=json.loads((ev/'cleanup.json').read_text()) if (ev/'cleanup.json').exists() else dict(result='FAIL')
abort=[x for x in rows if x['event'] in ('GUARD_ABORT','THERMAL_ABORT','GUARD_HARD_DEADLINE')]
known_problem=bool(reconciliation['result']!='PASS' or cleanup['result']!='PASS' or any(x['content'].get('forced') or x['content'].get('remaining_group') for x in operational) or abort or gaps or errors or failure_receipts or any(x['observed_down'] for x in lanes) or finalizer['returncode'] != 0)
# A hard deadline enforces acquisition closure but cannot certify pending RAW buffers or a full hour.
assessment='FAIL' if known_problem or duration<119 or duration>270 else 'INCONCLUSIVE'
last_raw=final_raw;last_l2=final_l2
for family,final,rkey,pkey in [('RAW',last_raw,'received','persisted'),('L2',last_l2,'received_frames','persisted_facts')]:
 final_lanes={(x['venue'],x['symbol'],x.get('stream','L2')):x for x in final.get('lanes',[])}
 for lane in (x for x in lanes if x['family']==family):
  final_lane=final_lanes.get((lane['venue'],lane['symbol'],lane['stream']),{})
  lane.update(received=final_lane.get(rkey),durably_persisted=final_lane.get(pkey),count_basis='POST_STOP_TELEMETRY' if final_lane else 'UNAVAILABLE_POST_STOP_TELEMETRY')
result=dict(cooldown=cooling,reconciliation=reconciliation,assessment=assessment,generated_at=datetime.datetime.now(datetime.timezone.utc).isoformat(),run_id=info['run_id'],source_sha=config['expected_commit'],
 temperature_policy='MONITOR_ONLY_NO_SOFTWARE_TEMPERATURE_CUTOFF',actual_service_runtime_seconds=duration,independent_capture_deadline_seconds=120,
 peak_temperature_c=max(temp),average_package_power_w=power_average,peak_package_power_w=max(x['power_w'] for x in powers),power_method='RAPL package energy delta / elapsed monotonic seconds; limits are not consumption',power_window='OWNER_START_THROUGH_POST_CLEANUP_OBSERVATION',
 throttle_counter_and_time_deltas=throttle,new_throttling=any(v!=0 for x in throttle.values() for v in x.values()),
 thermal_active_samples=sum(any(x['thermal_active'].values()) for x in samples),telemetry_samples=len(samples),telemetry_gaps_over_2_5_seconds=gaps,monitoring_aborts=abort,
 source_results=lanes,worker_exits_before_cutoff=worker_exits,worker_failure_diagnostics=errors,producer_failure_receipts=failure_receipts,
 worker_processes_observed=len(inventory),all_observed_worker_pids_reaped=True,backpressure={'raw_max_queue_rows':max((f['source']['raw'].get('queue_rows',0) for f in raws),default=0),'raw_final_queue_rows':last_raw.get('queue_rows'),'raw_final_spool_rows':last_raw.get('spool_rows'),'raw_write_failure':last_raw.get('write_failure'),'l2_max_spool_rows':max((f['source']['l2'].get('spool_rows',0) for f in l2s),default=0),'l2_final_spool_rows':last_l2.get('spool_rows'),'l2_states':sorted(set(f['source']['l2'].get('backpressure','UNKNOWN') for f in l2s))},
 native_certificates=native,operational_receipts=operational,post_stop_finalizer_exit=finalizer['returncode'],target=state,guard=guard,production=prod,
 production_unchanged=True,power_fan_settings_unchanged=True,automatic_startup_disabled=True,follow_on_collection_started=False,
 limitations=['A shared 120-second absolute capture deadline uses a dedicated planned-stop signal and permits up to 120 seconds of drain; final cgroup KILL is reserved for safety failures or the 270-second lifecycle deadline.','RAW acknowledgment/receipt totals are reconciled with verified landed Parquet rows, file sizes and hashes; L2 pending spool is checked separately.','RAW received records still queued at cutoff are not durable persistence or certified facts.','Partial UTC hours cannot PASS V2; no full-hour or 24H qualification is claimed.','Sampled temperatures and package energy deltas do not establish per-process CPU power.'])
write(ev/'FINAL-REPORT.json',result);write(HERE/'FINAL-REPORT.json',result)
text=f'''Collector supervised two-minute Collector Canary: {assessment}
Run: {info['run_id']}
Commit: {config['expected_commit']}
Runtime: {duration:.3f} seconds; independent capture cutoff: 120 seconds; graceful drain: up to 120 seconds.
Peak CPU temperature: {max(temp)} C; package power average/peak: {power_average:.2f}/{max(x['power_w'] for x in powers):.2f} W.
New throttling: {result['new_throttling']}; monitoring aborts: {len(abort)}.
Cooling observation: {cooling['status']}; see cooldown.json for peak timestamp, sampled observation duration and censored results.
All observed workers reaped; target and guard cgroups empty. Production remains inactive/disabled.
Temperature monitoring only; hardware protection and automatic fan control retained. Power/fan settings unchanged.
Receive/persistence counts are native observations; queued RAW is not durable.
'''
for drop,reading in cooling.get('drops',{}).items():
 text+=f"Cooling by {drop} C: first crossing={reading['first_crossing_seconds']} s; sustained 5s recovery start={reading['sustained_5s_start_seconds']} s; {reading['status']}.\n"
for lane in lanes:text+=f"{lane['family']} {lane['venue']} {lane['symbol']} {lane['stream']}: received={lane['received']} durable={lane['durably_persisted']} mean_receive_rate={lane['average_receive_rate_per_second']:.3f}/s health={lane['last_health']}\n"
text+='Native operational finalization after the enforced cutoff does not establish data certification. No full UTC hour qualified.\n'
write(ev/'FINAL-REPORT.txt',text);write(HERE/'FINAL-REPORT.txt',text)
subprocess.run(['journalctl','--no-pager','-o','short-iso-precise','-u',info['target'],'-u',info['guard']],check=True,stdout=(ev/'journal.txt').open('w'))
for p in (HERE/'FINAL-REPORT.json',HERE/'FINAL-REPORT.txt'):p.chmod(0o644)
print(text)

"""Start one approved isolated two-minute capture and supervise it to cleanup."""
import datetime,hashlib,json,os,shutil,subprocess,time
from pathlib import Path
from prepare import HERE,production_snapshot,write

info=json.loads((HERE/'prepared.json').read_text());base=Path(info['base']);ev=Path(info['evidence']);guard_cfg=json.loads(Path(info['guard_config']).read_text());config=json.loads((base/'collector.json').read_text())
def props(unit):return dict(x.split('=',1) for x in subprocess.check_output(['systemctl','show',unit,'-p','ActiveState,MainPID,ControlPID,ControlGroup,WatchdogUSec,Restart,RuntimeMaxUSec,ExecMainStartTimestampMonotonic,ExecMainExitTimestampMonotonic,Result,UnitFileState,NRestarts'],text=True).splitlines())
assert production_snapshot()==info['production_before']
assert json.loads((HERE/'preflight-result.json').read_text())['result']=='PASS'
assert json.loads((HERE/'deadline-validation.json').read_text())['result']=='PASS'
assert config['duration_ms']==120000 and config['shutdown_seconds']==120 and guard_cfg['duration_seconds']==120
assert guard_cfg['temperature_policy']=='MONITOR_ONLY_NO_SOFTWARE_TEMPERATURE_CUTOFF'
assert (base/'guard.py').read_bytes()==(HERE/'guard.py').read_bytes()
state=props(info['target']);assert state['RuntimeMaxUSec']=='4min 35s' and state['Restart']=='no'
assert not (ev/'STARTED-ONCE').exists()
root=Path(config['factual_root'])/config['run_id'];assert not root.exists()
assert props('microstructure-collector.service')['UnitFileState']=='disabled'
archive=ev/'harness';archive.mkdir(mode=0o755)
for p in base.iterdir():
 if p.is_file():shutil.copyfile(p,archive/p.name)
for p in Path('/run/systemd/system').glob(info['run_id']+'*.service'):
 if '-proof-' not in p.name and '-preflight-' not in p.name:shutil.copyfile(p,archive/p.name)
subprocess.run(['systemctl','start',info['guard']],check=True,timeout=8)
g=props(info['guard']);assert g['ActiveState']=='active' and g['WatchdogUSec']=='2s'
write(base/'EXPLICIT-LIVE-APPROVAL',info['target']+'\n')
write(ev/'AUTHORIZATION.json',dict(at=datetime.datetime.now(datetime.timezone.utc).isoformat(),text='Operator explicitly approved one supervised two-minute live Collector Canary. The existing temperature policy, hardware protection and automatic fan control remain unchanged. No power, fan or thermal-threshold tuning or follow-on collection.',source_sha=config['expected_commit'],maximum_capture_seconds=120,temperature_policy='MONITOR_ONLY'))
try:
 subprocess.run(['systemctl','start',info['target']],check=True,timeout=10)
 state=props(info['target']);assert state['ActiveState']=='active' and int(state['MainPID'])>0,state
 start=int(state['ExecMainStartTimestampMonotonic'])/1e6
 receipt=dict(result='STARTED',run_id=info['run_id'],target=info['target'],guard=info['guard'],source_sha=config['expected_commit'],temperature_policy='MONITOR_ONLY',independent_capture_deadline_seconds=120,graceful_drain_seconds=120,hard_lifecycle_seconds=270,systemd_runtime_seconds=275,started_utc=datetime.datetime.now(datetime.timezone.utc).isoformat(),started_monotonic=start,evidence=str(ev))
 write(HERE/'launch-receipt.json',receipt);write(ev/'launch-receipt.json',receipt)
 print(json.dumps(receipt),flush=True)
 previous_print=0;ever_pids={};last_values={}
 with (ev/'native-snapshots.jsonl').open('x') as log:
  while time.monotonic()-start<280:
   state=props(info['target']);g=props(info['guard'])
   if state['MainPID']=='0' and state['ControlPID']=='0' and state['ActiveState'] in ('inactive','failed'):break
   assert g['ActiveState']=='active' and g['WatchdogUSec']=='2s','INDEPENDENT_SUPERVISION_LOST'
   snap={'at':datetime.datetime.now(datetime.timezone.utc).isoformat(),'monotonic':time.monotonic(),'elapsed_seconds':time.monotonic()-start,'source':{},'workers':[]}
   for label,p in [('raw',root/'trade-state/source-telemetry.json'),('l2',root/'l2-state'/info['run_id']/'status.json')]:
    if p.exists():
     assert p.stat().st_size<4*1024*1024
     try:snap['source'][label]=json.loads(p.read_text())
     except (FileNotFoundError,json.JSONDecodeError):snap['source'][label]={'snapshot_unavailable':True}
   cg=Path('/sys/fs/cgroup/system.slice')/info['target']
   if cg.exists():
    for sub in cg.rglob('cgroup.procs'):
     try:pids=list(map(int,sub.read_text().split()))
     except FileNotFoundError:continue
     for pid in pids:
      try:cmd=Path('/proc',str(pid),'cmdline').read_bytes().replace(b'\0',b' ').decode(errors='replace')
      except FileNotFoundError:continue
      if 'workstation/dist/' in cmd:
       row={'pid':pid,'command':cmd};snap['workers'].append(row);ever_pids[str(pid)]=cmd
   log.write(json.dumps(snap)+'\n');log.flush();last_values=snap
   if snap['elapsed_seconds']-previous_print>=30:
    raw=snap['source'].get('raw',{});l2=snap['source'].get('l2',{})
    print(json.dumps({'elapsed_seconds':round(snap['elapsed_seconds'],1),'workers':len(snap['workers']),'raw_lanes':len(raw.get('lanes',[])),'raw_received':sum(x.get('received',0) for x in raw.get('lanes',[])),'raw_persisted':sum(x.get('persisted',0) for x in raw.get('lanes',[])),'l2_state':l2.get('capture_state'),'l2_spool_rows':l2.get('spool_rows'),'last_durable_write':raw.get('last_durable_write')}),flush=True)
    previous_print=snap['elapsed_seconds']
   time.sleep(1)
  else:raise RuntimeError('INDEPENDENT_DEADLINE_DID_NOT_FINISH')
 write(ev/'worker-inventory.json',ever_pids)
 write(ev/'last-native-snapshot.json',last_values)
finally:
 try:
  # Capture has either finished or a supervision assertion failed; no retry is allowed.
  subprocess.run(['systemctl','stop',info['target']],check=True,timeout=160)
  state=props(info['target'])
  assert state['MainPID']==state['ControlPID']=='0' and not state['ControlGroup']
  cooldown_end=time.monotonic()+guard_cfg.get('cooldown_seconds',0)+5
  while props(info['guard'])['ActiveState']=='active' and time.monotonic()<cooldown_end:
   time.sleep(.2)
  cooldown_state=props(info['guard'])
  assert cooldown_state['ActiveState']=='inactive' and cooldown_state['Result']=='success','COOLDOWN_SUPERVISION_FAILED'
  subprocess.run(['systemctl','stop',info['guard']],check=True,timeout=5)
  if (base/'EXPLICIT-LIVE-APPROVAL').exists():(base/'EXPLICIT-LIVE-APPROVAL').unlink()
  state=props(info['target']);g=props(info['guard']);p=props('microstructure-collector.service')
  assert state['MainPID']==state['ControlPID']==g['MainPID']==g['ControlPID']=='0'
  assert not state['ControlGroup'] and not g['ControlGroup']
  assert p['ActiveState']=='inactive' and p['UnitFileState']=='disabled' and production_snapshot()==info['production_before']
  write(ev/'cleanup.json',dict(result='PASS',target=state,guard=g,production=p,production_unchanged=True,approval_marker_removed=True))
  print(json.dumps({'result':'CAPTURE_STOPPED_CLEAN','state':state}),flush=True)
 except BaseException as error:
  if not (ev/'cleanup.json').exists():write(ev/'cleanup.json',dict(result='FAIL',classification='CLEANUP_FAILED',error=str(error)))
  raise

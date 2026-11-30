"""Two brief real-systemd dummy checks; no market connections."""
import json,os,pwd,grp,subprocess,time
from pathlib import Path
from prepare import HERE,units,write

info=json.loads((HERE/'prepared.json').read_text());base=Path(info['base'])
def props(u):return dict(x.split('=',1) for x in subprocess.check_output(['systemctl','show',u,'-p','MainPID,ControlPID,ActiveState,ControlGroup,ExecMainStartTimestampMonotonic,ExecMainExitTimestampMonotonic,Result'],text=True).splitlines())
results=[]
for mode in ('guard','systemd'):
 root=Path(info['local'])/('deadline-proof-'+mode);root.mkdir(mode=0o755)
 ev=root/'evidence';ev.mkdir(mode=0o755);dummy=root/'dummy';dummy.mkdir(mode=0o700);os.chown(dummy,pwd.getpwnam('microstructure').pw_uid,grp.getgrnam('microstructure').gr_gid)
 u=units(base,info['run_id']+'-proof-'+mode,ev,dict(dummy_root=str(dummy),duration_seconds=6,test_systemd_deadline_only=mode=='systemd'),dummy=True)
 path=Path('/run/systemd/system')/u['target']
 if mode=='guard':path.write_text(path.read_text().replace('RuntimeMaxSec=42s','RuntimeMaxSec=60s'))
 subprocess.run(['systemctl','daemon-reload'],check=True)
 try:
  subprocess.run(['systemctl','start',u['target']],check=True,timeout=8)
  end=time.monotonic()+55
  while time.monotonic()<end:
   state=props(u['target'])
   if state['ActiveState'] in ('inactive','failed') and state['ControlPID']=='0':break
   time.sleep(.05)
  else:raise RuntimeError('DUMMY_DEADLINE_NOT_ENFORCED')
  elapsed=(int(state['ExecMainExitTimestampMonotonic'])-int(state['ExecMainStartTimestampMonotonic']))/1e6
  assert (36<=elapsed<40 if mode=='guard' else 46<=elapsed<50),(mode,elapsed,state)
  children=[json.loads(p.read_text()) for p in dummy.glob('*.json')];assert len(children)==3
  assert all(not Path('/proc',str(c['pid'])).exists() for c in children)
  assert not state['ControlGroup']
  events=[json.loads(x) for x in (ev/'guard.jsonl').read_text().splitlines()]
  if mode=='guard':assert any(x['event']=='GUARD_HARD_DEADLINE' and x['action']=='FINAL_LIFECYCLE_CGROUP_KILL' for x in events)
  results.append(dict(mode=mode,result='PASS',seconds=elapsed,all_dummy_pids_reaped=True,independent_cgroup_kill=True))
 finally:subprocess.run(['systemctl','stop',u['target'],u['guard']],check=True,timeout=10)
write(HERE/'deadline-validation.json',dict(result='PASS',live_seconds=120,results=results,temperature_policy='MONITOR_ONLY'))
print(json.dumps(results))

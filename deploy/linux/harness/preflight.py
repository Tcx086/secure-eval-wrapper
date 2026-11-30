"""Guarded read-only native admission, followed by a read-only safety snapshot."""
import datetime
import hashlib
import json
import os
from pathlib import Path
import subprocess
import time

from prepare import HERE, production_snapshot, units, write


def properties(unit):
    text = subprocess.check_output(['systemctl','show',unit,'-p',
        'MainPID,ControlPID,ActiveState,SubState,Result,UnitFileState,Restart,RuntimeMaxUSec,TimeoutStopUSec,KillMode,KillSignal,SendSIGKILL,WatchdogUSec,BindsTo,After,ExecStart,ExecStop,ExecStopPost,ConditionResult,ControlGroup'],text=True)
    return dict(line.split('=',1) for line in text.splitlines())


def main():
    info=json.loads((HERE/'prepared.json').read_text());base=Path(info['base'])
    config=json.loads((base/'collector.json').read_text())
    suffix=datetime.datetime.now(datetime.timezone.utc).strftime('%H%M%S')
    evidence=Path(info['local'])/('read-only-preflight-'+suffix);evidence.mkdir(mode=0o755)
    # Same service isolation and guard; only operation is changed to native preflight.
    u=units(base,info['run_id']+'-preflight-'+suffix,evidence,dict(dummy_root=str(evidence)),dummy=True)
    live=(Path('/run/systemd/system')/info['target']).read_text()
    lines=[line for line in live.splitlines() if not line.startswith(('ConditionPathExists=','ExecStartPre=','ExecStop=')) and 'linux_collector.py finalize --config' not in line]
    text='\n'.join(lines)+'\n'
    text=text.replace(info['guard'],u['guard']).replace(info['guard_config'],u['guard_config'])
    text=text.replace('linux_collector.py run --config','linux_collector.py preflight --config')
    text+=f'StandardOutput=append:{evidence}/native.json\nStandardError=append:{evidence}/native.stderr\n'
    (Path('/run/systemd/system')/u['target']).write_text(text)
    subprocess.run(['systemctl','daemon-reload'],check=True)
    subprocess.run(['systemd-analyze','verify',str(Path('/run/systemd/system')/u['target'])],check=True)
    try:
        subprocess.run(['systemctl','start',u['target']],check=True,timeout=8)
        end=time.monotonic()+68
        while time.monotonic()<end:
            state=properties(u['target'])
            if state['ActiveState'] in ('inactive','failed') and state['ControlPID']=='0':
                break
            time.sleep(.2)
        else:
            raise RuntimeError('PREFLIGHT_TIMEOUT')
        assert state['Result']=='success',state
        native=json.loads((evidence/'native.json').read_text());assert native['result']=='PASS'
    finally:
        subprocess.run(['systemctl','stop',u['target'],u['guard']],timeout=10,check=True)
        (evidence/'journal.txt').write_text(subprocess.check_output(['journalctl','--no-pager','-o','short-monotonic','-u',u['target'],'-u',u['guard']],text=True))
    production=properties('microstructure-collector.service')
    live_state=properties(info['target']);guard_state=properties(info['guard'])
    assert production_snapshot()==info['production_before']
    assert production['ActiveState']=='inactive' and production['UnitFileState']=='disabled'
    assert live_state['ActiveState']=='inactive' and guard_state['ActiveState']=='inactive'
    assert live_state['MainPID']==live_state['ControlPID']==guard_state['MainPID']==guard_state['ControlPID']=='0'
    assert live_state['RuntimeMaxUSec']=='4min 35s' and live_state['TimeoutStopUSec']=='2min 30s'
    assert live_state['Restart']=='no'
    # systemd reports effective WatchdogUSec=infinity before the first start.
    # Require the exact configured interval here; launch must also check the
    # effective 2s watchdog after guard READY, before starting Collector.
    assert 'WatchdogSec=2s' in (Path('/run/systemd/system')/info['guard']).read_text().splitlines()
    assert info['guard'] in live_state['BindsTo'].split() and info['guard'] in live_state['After'].split()
    assert not (base/'EXPLICIT-LIVE-APPROVAL').exists()
    assert not (Path(info['evidence'])/'STARTED-ONCE').exists()
    assert not (Path(config['factual_root'])/config['run_id']).exists()
    # Protected runtime files match the reviewed workspace source.
    assert (base/'guard.py').read_bytes()==(HERE/'guard.py').read_bytes()
    hashes={str(p):hashlib.sha256(p.read_bytes()).hexdigest() for p in
        [base/'guard.py',base/'collector.json',Path(info['guard_config']),Path('/run/systemd/system')/info['target'],Path('/run/systemd/system')/info['guard']]}
    samples=[json.loads(s) for s in (evidence/'guard.jsonl').read_text().splitlines()]
    temperatures=[max(s['cpu_c'].values()) for s in samples if s['event']=='SAMPLE']
    powers=[s['power_w'] for s in samples if s['event']=='SAMPLE' and s['power_w'] is not None]
    report=dict(result='PASS',at=datetime.datetime.now(datetime.timezone.utc).isoformat(),run_id=info['run_id'],
        native=native,production_unchanged=True,production=production,canary=live_state,guard=guard_state,
        approval_present=False,live_started=False,isolated_config=config,protected_hashes=hashes,
        read_only_preflight_peak_cpu_c=max(temperatures),read_only_preflight_peak_power_w=max(powers),
        new_throttling=any(s.get('new_throttling',False) for s in samples))
    write(HERE/'preflight-result.json',report);write(evidence/'result.json',report)
    print(json.dumps(report,indent=2))


if __name__=='__main__':
    main()

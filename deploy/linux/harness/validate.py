"""Focused real-systemd fault injection. Executes only idle dummy processes."""
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import time
import datetime

from prepare import HERE, production_snapshot, units, write

INFO = json.loads((HERE/'prepared.json').read_text())
BASE = Path(INFO['base'])
ATTEMPT = datetime.datetime.now(datetime.timezone.utc).strftime('%H%M%S')
TESTS = Path(INFO['local'])/('tests-'+ATTEMPT)


def props(unit):
    raw = subprocess.check_output(['systemctl','show',unit,'-p',
        'MainPID,ControlPID,ActiveState,SubState,Result,ExecMainStartTimestampMonotonic,ExecMainExitTimestampMonotonic,ControlGroup'], text=True)
    return dict(line.split('=',1) for line in raw.splitlines())


def wait_for(fn, limit):
    end = time.monotonic()+limit
    while time.monotonic() < end:
        result = fn()
        if result:
            return result
        time.sleep(.02)
    raise RuntimeError('CONDITION_TIMEOUT')


def running(pid):
    try:
        return Path(f'/proc/{pid}/stat').read_text().split(') ')[1][0] != 'Z'
    except (FileNotFoundError, ProcessLookupError):
        return False


def run_case(case):
    root = TESTS/case; root.mkdir(mode=0o755)
    evidence = root/'evidence'; evidence.mkdir(mode=0o755)
    dummy = root/'dummy'; dummy.mkdir(mode=0o700)
    import pwd, grp
    os.chown(dummy, pwd.getpwnam('microstructure').pw_uid, grp.getgrnam('microstructure').gr_gid)
    fault = root/'fault'; fault.write_text('missing' if case=='startup-missing' else 'ok')
    config = dict(fault_file=str(fault), dummy_root=str(dummy),
                  test_systemd_deadline_only=case=='deadline',
                  test_cleanup_stall=case in ('cleanup-bound','cleanup-thermal'))
    u = units(BASE, INFO['run_id']+'-test-'+ATTEMPT+'-'+case, evidence, config, dummy=True)
    subprocess.run(['systemctl','daemon-reload'],check=True)
    start = time.monotonic()
    result = dict(case=case, **u)
    try:
        launched = subprocess.run(['systemctl','start',u['target']],timeout=8,capture_output=True,text=True)
        if case=='startup-missing':
            assert launched.returncode != 0
            assert not list(dummy.glob('*.json'))
            assert 'INJECTED_TELEMETRY_MISSING' in (evidence/'guard.jsonl').read_text()
            result.update(result='PASS', target_started=False, startup_error=launched.stderr)
            return result
        assert launched.returncode == 0, launched.stderr
        wait_for(lambda: len(list(dummy.glob('*.json')))==3,2)
        children = [json.loads(p.read_text()) for p in sorted(dummy.glob('*.json'))]
        guard = props(u['guard']); target = props(u['target'])
        events = [json.loads(x) for x in (evidence/'guard.jsonl').read_text().splitlines()]
        ready = next(x for x in events if x['event']=='READY')
        assert all(c['monotonic'] > ready['monotonic'] for c in children)
        assert ready['cgroup'] != children[0]['cgroup']
        assert len({c['sid'] for c in children}) > 1
        wait_for(lambda: 'TARGET_FIRST_SEEN' in (evidence/'guard.jsonl').read_text(), 2)
        injected = time.monotonic()
        if case in ('warning','throttle','package95','core95','package98','core98'):
            fault.write_text({'warning':'94','throttle':'throttle','package95':'95','core95':'core95','package98':'98','core98':'core98'}[case])
            time.sleep(2.2)
            assert all(running(c['pid']) for c in children)
            content=(evidence/'guard.jsonl').read_text()
            assert ('"new_throttling": true' in content if case=='throttle' else 'WARNING_START' in content)
            assert 'THERMAL_ABORT' not in content
            if case in ('package95','core95','package98','core98'): assert 'HOT95_START' in content
            fault.write_text('ok')
            time.sleep(.4)
            subprocess.run(['systemctl','stop','--no-block',u['target']],check=True)
        elif case in ('missing','error','stale','invalid'):
            fault.write_text(case)
        elif case=='watchdog-killed':
            os.kill(int(guard['MainPID']), signal.SIGKILL)
        elif case=='watchdog-stalled':
            os.kill(int(guard['MainPID']), signal.SIGSTOP)
        elif case in ('cleanup-bound','cleanup-thermal'):
            subprocess.run(['systemctl','stop','--no-block',u['target']],check=True)
            wait_for(lambda: (evidence/'guard.jsonl').exists() and 'STOP_POST_STARTED' in (evidence/'guard.jsonl').read_text(),2)
            assert props(u['guard'])['ActiveState']=='active'
            if case=='cleanup-thermal':
                injected=time.monotonic();fault.write_text('95')
        elif case!='deadline':
            raise RuntimeError(case)
        wait_for(lambda: all(not running(c['pid']) for c in children),63 if case=='deadline' else 5)
        workers_gone = time.monotonic()
        wait_for(lambda: props(u['target'])['ActiveState'] in ('inactive','failed') and props(u['target'])['ControlPID']=='0',8)
        wait_for(lambda: props(u['guard'])['ActiveState'] in ('inactive','failed'),4)
        final = props(u['target']); final_guard=props(u['guard'])
        assert not Path('/sys/fs/cgroup/system.slice',u['target']).exists()
        assert all(not Path(f'/proc/{c["pid"]}').exists() for c in children)
        if case=='deadline':
            actual=(int(final['ExecMainExitTimestampMonotonic'])-int(final['ExecMainStartTimestampMonotonic']))/1e6
            assert final['Result']=='timeout' and 59.9<=actual<61, (actual,final)
            result['systemd_runtime_seconds']=actual
        if case=='watchdog-stalled':
            assert final_guard['Result']=='watchdog',final_guard
        if case=='cleanup-bound':
            journal = subprocess.check_output(['journalctl','--no-pager','-o','short-monotonic','-u',u['target']],text=True)
            assert final['Result'] in ('signal','timeout'),final
            assert "stop-post' timed out" in journal, journal
            assert 4.9 <= time.monotonic()-injected < 7
        events = [json.loads(x) for x in (evidence/'guard.jsonl').read_text().splitlines()]
        if case in ('missing','error','stale','invalid'):
            reasons = {'missing':'INJECTED_TELEMETRY_MISSING','error':'INJECTED_TELEMETRY_ERROR','stale':'TELEMETRY_STALE','invalid':'INVALID_TEMPERATURE'}
            assert any(e.get('event')=='GUARD_ABORT' and e.get('reason','').startswith(reasons[case]) for e in events), events
        if case in ('thermal','core-thermal','cleanup-thermal'):
            assert any(e.get('event')=='THERMAL_ABORT' and e.get('injected_temperature_c')==95 for e in events), events
        result.update(result='PASS', children=children, ready=ready,
            workers_gone_after_trigger_seconds=workers_gone-injected,
            total_seconds=time.monotonic()-start, final=final, final_guard=final_guard,
            cgroup_removed=True, all_pids_reaped=True)
        return result
    finally:
        subprocess.run(['systemctl','stop',u['target'],u['guard']],timeout=10,check=False)
        journal=subprocess.check_output(['journalctl','--no-pager','-o','short-monotonic','-u',u['target'],'-u',u['guard']],text=True)
        (root/'journal.txt').write_text(journal)


def main():
    TESTS.mkdir(mode=0o755)
    assert production_snapshot()==INFO['production_before']
    # Update only this new root-owned harness; no production source edits.
    shutil.copyfile(HERE/'guard.py',BASE/'guard.py')
    results=[]
    try:
        for case in ('startup-missing','package95','core98','throttle','missing','error','stale','invalid','watchdog-killed','watchdog-stalled','cleanup-bound','deadline'):
            result=run_case(case); results.append(result)
            print(json.dumps(result),flush=True)
            write(TESTS/case/'result.json',result)
        assert production_snapshot()==INFO['production_before']
        assert not (BASE/'EXPLICIT-LIVE-APPROVAL').exists()
        assert not (Path(INFO['evidence'])/'STARTED-ONCE').exists()
        assert props('microstructure-collector.service')['MainPID']=='0'
        assert props(INFO['target'])['MainPID']=='0'
    finally:
        write(HERE/('validation-'+ATTEMPT+'.json'),dict(results=results, production_unchanged=production_snapshot()==INFO['production_before']))


if __name__=='__main__':
    main()

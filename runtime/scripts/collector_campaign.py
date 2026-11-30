"""Persistent operational campaign around the native owner; never data authority.

The ordinary Collector service still runs linux_collector.py and owns all market
workers. Only an explicitly authorized campaign may start a fresh native segment.
Failures and gaps are retained; acquisition is never resumed in a used root.
"""
import argparse
from contextlib import contextmanager
import fcntl
import datetime
import hashlib
import importlib.util
import json
import math
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import threading
import time
import uuid

from owned_lifetime_state import atomic_save, locked

REPO = Path(__file__).resolve().parents[2]
MAX_SECONDS = 86400
TARGET = 'microstructure-collector.service'
GUARD = 'microstructure-campaign.service'
_lease_spec = importlib.util.spec_from_file_location('continuous_lease', REPO/'deploy/linux/maintenance/continuous_lease.py')
lease = importlib.util.module_from_spec(_lease_spec)
_lease_spec.loader.exec_module(lease)
STOP = threading.Event()
EVENT_LOCK = threading.Lock()


def require(ok, message):
    if not ok:
        raise ValueError(message)


def read(path):
    return json.loads(Path(path).read_text())


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def child_environment():
    """Only the campaign owner may use its systemd notification socket."""
    return {key: value for key, value in os.environ.items()
            if key not in {'NOTIFY_SOCKET', 'WATCHDOG_PID', 'WATCHDOG_USEC'}}


def execute(args, timeout=15):
    return subprocess.check_output(args, text=True, stderr=subprocess.PIPE,
                                   timeout=timeout, env=child_environment()).strip()


def properties(unit):
    text = execute(['systemctl', 'show', unit, '-p',
                    'ActiveState,SubState,MainPID,ControlPID,ControlGroup,InvocationID,Result,UnitFileState'], 3)
    return dict(line.split('=', 1) for line in text.splitlines())


@contextmanager
def activation_lock(config):
    with (Path(config['state_root'])/'activation.lock').open('a') as handle:
        fcntl.flock(handle,fcntl.LOCK_EX)
        yield


def now():
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def trusted(path):
    path = Path(path)
    require(path.is_absolute(), 'configuration must be absolute')
    for parent in (path, *path.parents):
        require(not parent.is_symlink(), 'linked configuration path')
        info = parent.stat()
        require(info.st_uid == 0 and not info.st_mode & 0o022, 'administrator-owned configuration required')
    return read(path)


def profile(value):
    optional = {'maintenance_renewal','streaming_runs'}
    keys = {'version', 'mode', 'duration_seconds', 'segment_seconds', 'finalization_seconds',
            'shutdown_seconds', 'recovery_backoff_seconds', 'maximum_owner_recoveries',
            'observation_seconds', 'minimum_evidence_free_bytes', 'temperature_policy'}
    require(keys <= set(value) <= keys | optional and value['version'] == 1, 'invalid campaign profile')
    require(value['mode'] in ('bounded', 'continuous'), 'invalid campaign mode')
    if value['mode'] == 'bounded':
        require(type(value['duration_seconds']) is int and 1 <= value['duration_seconds'] <= MAX_SECONDS,
                'bounded campaign must be 1 second..24 hours')
    else:
        require(value['duration_seconds'] is None, 'continuous mode uses duration_seconds=null')
    for key, low, high in [('segment_seconds', 1, MAX_SECONDS), ('finalization_seconds', 600, 7200),
                           ('shutdown_seconds', 1, 120), ('recovery_backoff_seconds', 30, 3600),
                           ('maximum_owner_recoveries', 0, 100), ('observation_seconds', 10, 300)]:
        require(type(value[key]) is int and low <= value[key] <= high, 'invalid '+key)
    require(type(value['minimum_evidence_free_bytes']) is int and value['minimum_evidence_free_bytes'] >= 53687091200,
            'evidence floor cannot be below 50GiB')
    require(value['temperature_policy'] == 'MONITOR_ONLY_NO_SOFTWARE_TEMPERATURE_CUTOFF', 'thermal policy change forbidden')
    require(type(value.get('streaming_runs',False)) is bool,'invalid streaming run switch')
    renewal = value.get('maintenance_renewal')
    if renewal is not None:
        require(set(renewal) == {'enabled','hours','before_seconds','retry_seconds','review_max_days'} and renewal['enabled'] is True, 'invalid automatic renewal policy')
        for key,low,high in [('hours',48,192),('before_seconds',7200,172800),('retry_seconds',60,3600),('review_max_days',1,28)]:
            require(type(renewal[key]) is int and low <= renewal[key] <= high,'invalid renewal '+key)
        require(renewal['before_seconds'] < renewal['hours']*3600-lease.DRAIN,'renewal threshold must precede the next deadline')
    return value


def seconds_left(state, boot, wall, monotonic):
    """A restart never renews a finite campaign. Same-boot time is monotonic."""
    if state['end_utc_ms'] is None:
        return None
    if state['boot_id'] == boot:
        return max(0., state['end_monotonic'] - monotonic)
    return max(0., (state['end_utc_ms'] - wall * 1000) / 1000)


def choose_segment(state, settings, boot, wall, monotonic):
    left = seconds_left(state, boot, wall, monotonic)
    if left is None:
        return settings['segment_seconds']
    # The explicit absolute end still bounds acquisition. Round the duration
    # envelope up so a subsecond remainder cannot fail native deadline admission.
    return max(0, min(settings['segment_seconds'], math.ceil(left)))


def anchor_window(config, state):
    if state['end_utc_ms'] is None and config['profile']['mode']=='bounded' and state['segments']:
        first = state['segments'][0]
        init = Path(first['config']['factual_root'])/first['run_id']/'init.json'
        if init.exists():
            state['end_utc_ms'] = read(init)['start_ms']+config['profile']['duration_seconds']*1000
            state['end_monotonic'] = time.monotonic()+state['end_utc_ms']/1000-time.time()


def notify(message):
    address = os.environ['NOTIFY_SOCKET']
    if address.startswith('@'):
        address = '\0' + address[1:]
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as connection:
        connection.connect(address)
        connection.sendall(message.encode())


def event(config, kind, **fields):
    path = Path(config['evidence']) / 'campaign.jsonl'
    with EVENT_LOCK:
        existed=path.exists()
        with path.open('a') as stream:
            stream.write(json.dumps(dict(at=now(), monotonic=time.monotonic(), event=kind, **fields))+'\n')
            stream.flush()
            os.fsync(stream.fileno())
        if not existed:
            fd=os.open(path.parent,os.O_RDONLY|os.O_DIRECTORY)
            try:os.fsync(fd)
            finally:os.close(fd)


def telemetry(config):
    # Reuse only the qualified read-only hardware reader, not any Canary clock,
    # launcher, assertion, unit generator, lifecycle logic or approval marker.
    filename = REPO / 'deploy/linux/harness/guard.py'
    spec = importlib.util.spec_from_file_location('qualified_thermal_reader', filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.Telemetry({'power_baseline': config['power_baseline']})


def native_config(config, run_id, seconds):
    value = dict(config['template'])
    value.pop('capture_deadline_ms',None)
    runtime = Path(config['state_root']) / 'segments' / run_id
    if config['profile'].get('streaming_runs'): value['continuous_acquisition']=True
    value.update(operation='capture', run_id=run_id, duration_ms=seconds*1000,
                 runtime_root=str(runtime/'runtime'), temporary_root=str(runtime/'tmp'))
    return value


def create_segment(config, state, seconds):
    import grp
    import pwd
    run_id = config['campaign_id']+'-'+str(len(state['segments'])+1).zfill(4)
    require(len(run_id) <= 64 and seconds > 0, 'invalid segment')
    value = native_config(config, run_id, seconds)
    # Native contracts retain their bounded duration and exact end. Continuous
    # campaigns never add a noncanonical capture_deadline_ms configuration key.
    uid = pwd.getpwnam(value['service_user']).pw_uid
    gid = grp.getgrnam(value['service_group']).gr_gid
    folder = Path(config['state_root']) / 'segments' / run_id
    folder.mkdir(mode=0o755)
    # The guard uses UMask=0077; this root-owned parent must remain traversable
    # by the dedicated native account. Child state/data permissions stay private.
    folder.chmod(0o755)
    for key in ('runtime_root', 'temporary_root'):
        Path(value[key]).mkdir(mode=0o700)
        os.chown(value[key], uid, gid)
    atomic_save(Path(config['collector_config']), value)
    os.chmod(config['collector_config'], 0o640)
    os.chown(config['collector_config'], 0, gid)
    entry = dict(run_id=run_id, prepared_at=now(), duration_seconds=seconds,
                 config=value, config_sha256=digest(config['collector_config']), invocation_id=None,
                 started_at=None, terminal=None, boot_id=Path('/proc/sys/kernel/random/boot_id').read_text().strip())
    state['segments'].append(entry)
    atomic_save(Path(config['state_root'])/'state.json', state)
    return entry


def service_user(config, *args, timeout=180):
    template = config['template']
    env = {**child_environment(), 'MICROSTRUCTURE_ROLE': 'COLLECTOR', 'COLLECTOR_CONFIG': config['collector_config'],
           'PYTHONDONTWRITEBYTECODE': '1', 'GIT_OPTIONAL_LOCKS': '0', 'PYTHONNOUSERSITE': '1'}
    for key in list(env):
        if key.startswith('MICROSTRUCTURE_CANARY_') or key == 'MICROSTRUCTURE_CAPTURE_DEADLINE_MS':
            del env[key]
    result = subprocess.run(['runuser', '-u', template['service_user'], '--', template['python'], '-B', *args],
                            capture_output=True, text=True, timeout=timeout, env=env, cwd=REPO)
    return dict(returncode=result.returncode, stdout=result.stdout, stderr=result.stderr)


def retarget_monitoring(config, native):
    """Retarget existing observers only. Credentials and thresholds stay intact."""
    factual = str(Path(native['factual_root'])/native['run_id'])
    replacements = {'DASHBOARD_STATE_ROOT': native['runtime_root'], 'COLLECTOR_LIFECYCLE_ROOT': native['runtime_root'],
                    'COLLECTOR_PUBLICATION_ROOT': native['dataset_root'], 'MICROSTRUCTURE_RUN_ROOT': factual}
    monitoring = Path('/etc/microstructure/monitoring.env')
    lines = monitoring.read_text().splitlines()
    found = set()
    for index, line in enumerate(lines):
        key = line.split('=', 1)[0]
        if key in replacements:
            lines[index] = key+'='+json.dumps(replacements[key]); found.add(key)
    require(found == set(replacements), 'existing monitoring target fields missing')
    lines=[line for line in lines if not line.startswith('DASHBOARD_MAINTENANCE_ROOT=')]
    lines.append('DASHBOARD_MAINTENANCE_ROOT=/etc/acquisition-maintenance')
    temporary = monitoring.with_suffix('.campaign-tmp')
    temporary.write_text('\n'.join(lines)+'\n'); temporary.chmod(0o640)
    os.chown(temporary, monitoring.stat().st_uid, monitoring.stat().st_gid)
    os.replace(temporary, monitoring)
    # Discover the deployed dashboard command, preserving its build and other args.
    unit = execute(['systemctl', 'cat', 'microstructure-dashboard.service'])
    command = [line[len('ExecStart='):] for line in unit.splitlines() if line.startswith('ExecStart=') and line!='ExecStart='][-1]
    import shlex
    argv = shlex.split(command)
    require(len(argv)>1 and argv[1].endswith('/dashboard/collector-server.mjs'),'unrecognized dashboard entrypoint')
    argv[1]=str(REPO/'dashboard/collector-server.mjs')
    for flag, value in [('--state-root', native['runtime_root']), ('--lifecycle-root', native['runtime_root']),
                        ('--publication-root', native['dataset_root']), ('--run-root', factual)]:
        require(flag in argv, 'existing dashboard lacks '+flag)
        argv[argv.index(flag)+1] = value
    dropin = Path('/etc/systemd/system/microstructure-dashboard.service.d/99-active-collector-run.conf')
    dropin.write_text('[Service]\nWorkingDirectory='+str(REPO)+'\nExecStart=\nExecStart='+shlex.join(argv)+'\n')
    execute(['systemctl', 'daemon-reload'])
    execute(['systemctl', 'restart', 'microstructure-dashboard.service', 'microstructure-heartbeat.service'])
    event(config, 'MONITORING_RETARGETED', run_id=native['run_id'])


def admit(config):
    state = read(Path(config['state_root'])/'state.json')
    auth = trusted(config['authorization'])
    require(auth['campaign_sha256'] == digest(config['config_path']) and state['authorization_id'] == auth['authorization_id'], 'authorization mismatch')
    require(state['status'] == 'RUNNING' and not (Path(config['state_root'])/'SAFETY-STOP.json').exists(), 'campaign is not admitted')
    require(choose_segment(state, config['profile'], Path('/proc/sys/kernel/random/boot_id').read_text().strip(), time.time(), time.monotonic()) > 0, 'campaign expired')
    require(properties(GUARD)['ActiveState'] == 'active', 'independent guard not ready')
    segment = state['segments'][-1]
    require(digest(config['collector_config']) == segment['config_sha256'], 'native configuration drift')
    require(not (Path(segment['config']['factual_root'])/segment['run_id']).exists(), 'single-use capture root already exists')


def finish_segment(config, state, entry, observation):
    require(observation['MainPID'] == observation['ControlPID'] == '0' and not observation['ControlGroup'], 'workers remain after exit')
    native = entry['config']
    # Native stop-post has already run; it is safe to repeat its missing-receipt
    # finalization, including after reboot. Never invoke acquisition/recovery here.
    result = service_user(config, str(REPO/'runtime/scripts/linux_collector.py'), 'finalize', '--config', config['collector_config'], timeout=10)
    require(result['returncode'] == 0, 'native failure finalization failed')
    root = Path(native['factual_root'])/entry['run_id']
    certificates = {}
    for name in ('v2-acquisition-terminal.json', 'v2-run-certificate.json'):
        path = root/name
        if path.exists():
            value=read(path)
            certificates[name] = dict(path=str(path),sha256=digest(path),
                                      summary={key:value[key] for key in ('schema_version','run_id','result','verdict','final_authority') if key in value})
        else:certificates[name]=None
    active=Path(native.get('runtime_root','/nonexistent'))/'active.json'
    lifecycle=None
    if active.exists():
        lifecycle_file=active.parent/read(active)['attempt']/'lifecycle.json'
        if lifecycle_file.exists(): lifecycle=read(lifecycle_file)
    entry['terminal'] = dict(at=now(), service=observation, native=certificates, lifecycle=lifecycle, finalize=result)
    journal = subprocess.run(['journalctl', '-u', TARGET, '--since', entry['prepared_at'], '--no-pager', '-o', 'short-iso-precise'], capture_output=True, text=True, timeout=15, env=child_environment())
    (Path(config['evidence'])/(entry['run_id']+'-journal.txt')).write_text(journal.stdout)
    event(config, 'SEGMENT_TERMINAL', run_id=entry['run_id'], evidence=entry['terminal'])
    atomic_save(Path(config['state_root'])/'state.json', state)


def verify_bindings():
    bindings=execute(['systemctl','show',TARGET,'--value','-p','BindsTo']).split()
    require(set(bindings)=={'srv-microstructure-hot.mount',GUARD},'effective Collector dependencies include a spent or missing guard/mount')


def operational_gate(config):
    verify_bindings()
    if config['profile']['mode'] == 'continuous':
        confirmed_window(config)
        from linux_collector import maintenance_admission
        maintenance_admission(dict(duration_ms=60000,shutdown_seconds=120,service_unit=GUARD),active=True)
    authorization=trusted(config['authorization'])
    require(authorization['campaign_sha256']==digest(config['config_path']),'authorized campaign configuration drift')
    prepared=read(Path(config['evidence'])/'prepared.json')
    for path,expected in prepared.get('unit_sha256',{}).items():
        require(digest(path)==expected,'installed supervision changed: '+path)
    clock = execute(['chronyc', '-n', 'tracking'], 5)
    from linux_collector import clock_status
    clock_status(clock)  # Same external synchronization admission as the native owner.
    storage = read('/var/lib/microstructure-deployment/health.json')
    age = time.time()-datetime.datetime.fromisoformat(storage['at']).timestamp()
    require(storage['result']=='PASS' and 0 <= age <= 150, 'independent storage health unavailable/failed/stale')
    free = os.statvfs(config['evidence'])
    require(free.f_bavail*free.f_frsize >= config['profile']['minimum_evidence_free_bytes'], 'evidence storage floor reached')


def startup_gate(config):
    # Reuse existing chrony/storage services; boot does not imply their first
    # observations have completed. No acquisition is allowed while waiting.
    until=time.monotonic()+120
    while not STOP.is_set():
        try:
            operational_gate(config);return
        except Exception as error:
            require(time.monotonic()<until,'boot admission did not become ready: '+str(error))
            event(config,'WAITING_FOR_BOOT_ADMISSION',reason=str(error))
            STOP.wait(2)
    raise RuntimeError('campaign stopped before boot admission')


def next_segment_seconds(config, state, boot, wall, monotonic):
    seconds = choose_segment(state, config['profile'], boot, wall, monotonic)
    if config['profile']['mode'] == 'continuous':
        # End capture early enough for the full native certification/finalization
        # budget, then retain the separate bounded process-drain reserve.
        seconds = max(0, min(seconds, math.floor(confirmed_window(config)['stop_monotonic']
                            - monotonic - config['profile']['finalization_seconds'] - 150)))
    return seconds


def confirmed_window(config):
    value = lease.read_window()
    require(value and value['campaign_id'] == config['campaign_id']
            and value['config_sha256'] == digest(config['config_path'])
            and value.get('invocation_id') == properties(GUARD)['InvocationID'],
            'continuous campaign needs its exact operator-confirmed maintenance window')
    return value


def renewal_admission(config):
    operational_gate(config)
    require(execute(['git','-c',f'safe.directory={REPO}','-C',str(REPO),'rev-parse','HEAD'])==config['template']['expected_commit'],'renewal release mismatch')
    require(not execute(['git','-c',f'safe.directory={REPO}','-C',str(REPO),'status','--porcelain']),'renewal source drift')
    from collector_build import verify
    verify(REPO,config['template']['expected_commit'])
    import linux_storage
    require(linux_storage.health(config['template'])['result']=='PASS','renewal storage identity failed')
    from linux_collector import maintenance_admission
    maintenance_admission(dict(duration_ms=60000,shutdown_seconds=120,service_unit=TARGET),active=True)


def renewal_capture_gate(config,state,window):
    require(time.monotonic() < window['stop_monotonic']-config['profile']['finalization_seconds']-150,
            'receiver cutoff reached; cannot renew a finalizing session')
    entry=(state.get('segments') or [None])[-1]
    require(entry and entry.get('invocation_id') and entry.get('started_at'),'no admitted acquisition owner to renew')
    current=properties(TARGET)
    require(current.get('MainPID')!='0' and current.get('ActiveState')=='active'
            and current.get('InvocationID')==entry['invocation_id'],'acquisition invocation changed or stopped')
    require(digest(config['collector_config'])==entry['config_sha256'],'acquisition configuration drift')
    native=entry['config']
    snapshot=read(Path(native['factual_root'])/native['run_id']/'trade-state/source-telemetry.json')
    age=time.time()-datetime.datetime.fromisoformat(snapshot['observed_at']).timestamp()
    require(snapshot.get('schema_version')=='collector-source-telemetry-v1' and snapshot.get('run_id')==native['run_id']
            and snapshot.get('state')=='RUNNING' and 0 <= age <= 30 and not snapshot.get('write_failure'),
            'acquisition is finalizing, failed or stale; renewal forbidden')


def automatic_renewal(config, state):
    """Only the live, explicitly authorized owner can request a finite extension.
    Reads/status/reboots never renew. Failure leaves the old deadline untouched.
    """
    settings=config['profile'].get('maintenance_renewal')
    if not settings or STOP.is_set(): return
    window=confirmed_window(config)
    mono=time.monotonic()
    health=dict(schema_version='continuous-maintenance-health-v1',campaign_id=config['campaign_id'],
                campaign_sha256=digest(config['config_path']),at=now(),generation=window['generation'],
                stop_at_unix=window['expires_unix']-lease.DRAIN,expires_unix=window['expires_unix'])
    health.update(state.get('maintenance_renewal',dict(result='PROTECTED')))
    if config.get('supplementary_derivatives'):
        health['maintenance_review'] = trusted(config['authorization']).get('maintenance_review')
    health['at']=now()
    atomic_save(lease.PATH.with_name('continuous-status.json'),health)
    os.chmod(lease.PATH.with_name('continuous-status.json'),0o644)
    if window['stop_monotonic']-mono > settings['before_seconds']: return
    if mono-state.get('renewal_attempt_monotonic',-1e30) < settings['retry_seconds']: return
    state['renewal_attempt_monotonic']=mono
    try:
        with activation_lock(config):
            require(not STOP.is_set() and not (Path(config['state_root'])/'SAFETY-STOP.json').exists(),'stop prevents renewal')
            auth=trusted(config['authorization'])
            require(auth['campaign_sha256']==digest(config['config_path']),'renewal configuration drift')
            review=auth.get('maintenance_review') or {}
            boot=Path('/proc/sys/kernel/random/boot_id').read_text().strip()
            require(review.get('boot_id')==boot and type(review.get('until_monotonic')) in (int,float)
                    and mono < review['until_monotonic'],'security maintenance review expired')
            # Rechecks current policy, enrolled invocation, emergency override,
            # supervision fingerprints, clock, mount identity and evidence floor.
            renewal_capture_gate(config,state,window)
            renewal_admission(config)
            hours=min(settings['hours'],int((review['until_monotonic']-mono)//3600))
            require(hours>=2,'security review leaves no safe renewal budget')
            require(mono+hours*3600 > window['expires_monotonic'],'review does not allow an extension')
            value=lease.issue(config['config_path'],hours,'Automatic renewal after complete live maintenance admission',renew=True)
            event(config,'MAINTENANCE_AUTO_RENEWED',generation=value['generation'],expires_monotonic=value['expires_monotonic'],review_until_monotonic=review['until_monotonic'])
            state['maintenance_renewal']=dict(result='PASS',generation=value['generation'],source_sha=config['template']['expected_commit'],at=now())
    except Exception as error:
        # Visible on every bounded retry; no new owner or package command here.
        event(config,'MAINTENANCE_RENEWAL_BLOCKED',reason=str(error),stop_monotonic=window['stop_monotonic'])
        state['maintenance_renewal']=dict(result='BLOCKED',reason=str(error),at=now(),stop_monotonic=window['stop_monotonic'])


def renew(config, hours, reason):
    require(os.geteuid()==0, 'administrator identity required')
    with activation_lock(config):
        require(not STOP.is_set() and not (Path(config['state_root'])/'SAFETY-STOP.json').exists(), 'stop prevents renewal')
        window = confirmed_window(config)
        auth = trusted(config['authorization'])
        review = auth.get('maintenance_review') or {}
        boot = Path('/proc/sys/kernel/random/boot_id').read_text().strip()
        require(auth['campaign_sha256']==digest(config['config_path']) and review.get('boot_id')==boot
                and type(hours) is int and 1 <= hours <= 192
                and time.monotonic()+hours*3600 <= review.get('until_monotonic', 0), 'renewal needs a current security maintenance review')
        renewal_capture_gate(config, read(Path(config['state_root'])/'state.json'), window)
        renewal_admission(config)
        return lease.issue(config['config_path'], hours, reason, renew=True)


def supplementary_start(config, state):
    """Optional service failure is operational evidence, never native certification."""
    if not config.get('supplementary_derivatives'):
        return
    boot = Path('/proc/sys/kernel/random/boot_id').read_text().strip()
    if state.get('supplementary_attempted_boot') == boot:
        return
    with activation_lock(config):
        if STOP.is_set() or (Path(config['state_root'])/'SAFETY-STOP.json').exists():
            return
        state['supplementary_attempted_boot'] = boot
        try:
            execute(['systemctl','start','microstructure-derivatives.service'],15)
            event(config,'SUPPLEMENTARY_START',result='REQUESTED_NOT_LANDED')
        except Exception as error:
            event(config,'SUPPLEMENTARY_START',result='UNAVAILABLE',reason=str(error))


def control(config, started, errors):
    """Slow admission/observation work never blocks thermal samples/watchdog."""
    try:
        state_path = Path(config['state_root'])/'state.json'
        state = read(state_path)
        anchor_window(config,state)
        boot = Path('/proc/sys/kernel/random/boot_id').read_text().strip()
        if state['boot_id'] != boot:
            require(choose_segment(state, config['profile'], boot, time.time(), time.monotonic()) > 0, 'campaign expired during reboot')
            left = seconds_left(state, boot, time.time(), time.monotonic())
            state['boot_id'] = boot
            state['end_monotonic'] = None if left is None else time.monotonic()+left
            event(config, 'REBOOT_COVERAGE_GAP', last_observation=state.get('last_observation'), resumed_at=now())
        state['status'] = 'RUNNING'; atomic_save(state_path, state)
        observed_running = False
        while not STOP.is_set():
            automatic_renewal(config,state)
            # The first owner can die before the first operational observation.
            # Recover its immutable native window before choosing any retry.
            anchor_window(config,state)
            entry = state['segments'][-1] if state['segments'] else None
            service = properties(TARGET)
            if service['MainPID'] != '0':
                require(entry is not None and digest(config['collector_config']) == entry['config_sha256'], 'unowned or changed native workload')
                require(entry['boot_id'] == boot, 'foreign boot workload')
                if not observed_running:
                    entry['started_at'] = entry['started_at'] or now()
                    entry['invocation_id'] = entry['invocation_id'] or service['InvocationID']
                    observed_running = True
                require(service['InvocationID'] == entry['invocation_id'], 'native invocation changed outside campaign')
            elif service['ActiveState'] in ('inactive', 'failed') and service['ControlPID'] == '0':
                if entry and entry['terminal'] is None:
                    finish_segment(config, state, entry, service)
                if entry and config['profile'].get('streaming_runs'):
                    lifecycle=entry['terminal'].get('lifecycle') or {}
                    require(lifecycle.get('status')=='COMPLETED' and not lifecycle.get('storage_failure')
                            and not lifecycle.get('forced') and not lifecycle.get('remaining_group'),'continuous acquisition owner failed; inspection required')
                    event(config,'CONTINUOUS_SESSION_ENDED',run_id=entry['run_id'])
                    atomic_save(Path(config['state_root'])/'SAFETY-STOP.json',dict(at=now(),reason='MAINTENANCE_CONFIRMATION_EXPIRED'))
                    state['status']='MAINTENANCE_DUE'
                    atomic_save(state_path,state);STOP.set();return
                seconds = next_segment_seconds(config, state, boot, time.time(), time.monotonic())
                if not seconds:
                    state['status'] = 'MAINTENANCE_DUE' if config['profile']['mode']=='continuous' else 'COMPLETED_WITH_EVIDENCE'
                    if config['profile']['mode']=='continuous':
                        atomic_save(Path(config['state_root'])/'SAFETY-STOP.json',dict(at=now(),reason='MAINTENANCE_CONFIRMATION_EXPIRED'))
                    atomic_save(state_path, state); STOP.set(); return
                if entry:
                    init = Path(entry['config']['factual_root'])/entry['run_id']/'init.json'
                    natural = (init.exists() and time.time()*1000 >= read(init)['end_ms']
                               and entry['terminal']['native']['v2-acquisition-terminal.json'] is not None)
                    lifecycle=entry['terminal'].get('lifecycle') or {}
                    require(not lifecycle.get('storage_failure'),'native storage failure requires inspection')
                    raw=Path(entry['config']['factual_root'])/entry['run_id']/'trade-state/source-telemetry.json'
                    if raw.exists():require(not read(raw).get('write_failure'),'native RAW write failure requires inspection')
                    if natural:
                        event(config, 'ROLLOVER_COVERAGE_GAP', prior_run=entry['run_id'], at_recovery=now())
                    else:
                        reboot_interruption=(entry['boot_id'] != boot and lifecycle.get('signal') in (signal.SIGTERM,signal.SIGINT)
                                             and not lifecycle.get('forced') and not lifecycle.get('remaining_group'))
                        require(entry['terminal']['native']['v2-acquisition-terminal.json'] is None or reboot_interruption,
                                'native pipeline failure requires inspection, not automatic acquisition retry')
                        require(not lifecycle.get('signal') or entry['boot_id'] != boot,
                                'same-boot operator/service interruption is not a restart request')
                        state['owner_recoveries'] += 1
                        require(state['owner_recoveries'] <= config['profile']['maximum_owner_recoveries'], 'owner recovery budget exhausted')
                        event(config, 'OWNER_LOSS_COVERAGE_GAP', prior_run=entry['run_id'], last_observation=state.get('last_observation'), at_recovery=now())
                        if STOP.wait(config['profile']['recovery_backoff_seconds']): return
                        seconds = next_segment_seconds(config, state, boot, time.time(), time.monotonic())
                        if not seconds:
                            state['status']='COMPLETED_WITH_EVIDENCE'; atomic_save(state_path,state); STOP.set(); return
                require(not (Path(config['state_root'])/'SAFETY-STOP.json').exists(), 'safety stop latched')
                if entry is None or entry['boot_id'] != boot:startup_gate(config)
                else:operational_gate(config)
                # Fresh storage, clock/build admission before every new root.
                entry = create_segment(config, state, seconds)
                preflight = service_user(config, str(REPO/'runtime/scripts/linux_collector.py'), 'preflight', '--config', config['collector_config'])
                event(config, 'NATIVE_PREFLIGHT', run_id=entry['run_id'], **preflight)
                require(preflight['returncode'] == 0, 'native preflight rejected recovery')
                retarget_monitoring(config, entry['config'])
                with activation_lock(config):
                    require(not STOP.is_set(), 'stop requested before owner activation')
                    admit(config)
                    execute(['systemctl', 'reset-failed', TARGET])
                    execute(['systemctl', 'start', TARGET], 15)
                observed_running = False
            if entry and entry['started_at']:
                init = Path(entry['config']['factual_root'])/entry['run_id']/'init.json'
                if init.exists():
                    supplementary_start(config,state)
                    if state['end_utc_ms'] is None and config['profile']['mode']=='bounded':
                        anchor_window(config,state)
                        event(config,'CAMPAIGN_WINDOW_FIXED',end_utc_ms=state['end_utc_ms'],native_run=entry['run_id'])
                    # Native shutdown is allowed its full finite finalization
                    # budget; never extend the original campaign deadline.
                    end = read(init)['end_ms']/1000
                    if not config['profile'].get('streaming_runs'):
                        require(time.time() <= end+config['profile']['finalization_seconds']+150, 'native lifecycle hard deadline')
            import urllib.request
            try:
                with urllib.request.urlopen('http://127.0.0.1:8787/api/collector', timeout=3) as response:
                    observation = json.load(response)
            except Exception as error:
                observation = dict(state='UNAVAILABLE',reason=type(error).__name__,coverage_gap=True)
            event(config, 'OPERATIONS', service=service, observation=observation)
            operational_gate(config)
            state['last_observation'] = now(); atomic_save(state_path, state)
            started.set()
            if STOP.wait(config['profile']['observation_seconds']): return
    except BaseException as error:
        marker=Path(config['state_root'])/'SAFETY-STOP.json'
        if marker.exists() and read(marker).get('reason') in ('OPERATOR_STOP','MAINTENANCE_CONFIRMATION_EXPIRED'):
            event(config,'CONTROL_CANCELLED_AFTER_STOP',detail=str(error))
            STOP.set();return
        errors.append(str(error)); STOP.set()


def guard(config):
    require(os.geteuid() == 0, 'guard requires administrator identity')
    profile(config['profile'])
    require(not (Path(config['state_root'])/'SAFETY-STOP.json').exists(), 'latched safety failure requires inspection')
    auth = trusted(config['authorization'])
    state = read(Path(config['state_root'])/'state.json')
    require(auth['campaign_sha256'] == digest(config['config_path']) and auth['authorization_id']==state['authorization_id'], 'authorization mismatch')
    require(state['status'] in ('AUTHORIZED', 'RUNNING'), 'campaign is terminal; no replay')
    require(choose_segment(state, config['profile'], Path('/proc/sys/kernel/random/boot_id').read_text().strip(), time.time(), time.monotonic()) > 0, 'authorization expired')
    if config['profile']['mode'] == 'continuous':
        lease.bind(config, properties(GUARD)['InvocationID'])
    monitor = telemetry(config)
    errors = []; started = threading.Event(); thread = None
    def stopped(*_):
        # Systemd also sends TERM during orderly host shutdown. Persistent
        # cancellation is explicit through the stop command, not guessed here.
        STOP.set()
    for signum in (signal.SIGTERM, signal.SIGINT): signal.signal(signum, stopped)
    try:
        baseline = monitor.sample(monitor.temperatures())
        event(config, 'TELEMETRY_READY', sample=baseline, topology=monitor.topology)
        notify('READY=1\nWATCHDOG=1')
        thread = threading.Thread(target=control, args=(config,started,errors), daemon=True); thread.start()
        previous = time.monotonic()
        wall_offset = time.time()-previous
        STOP.wait(1)
        while not STOP.is_set():
            if config['profile']['mode'] == 'continuous':
                window = confirmed_window(config)
                if time.monotonic() >= window['stop_monotonic']:
                    STOP.set()
                    atomic_save(Path(config['state_root'])/'SAFETY-STOP.json', dict(at=now(),reason='MAINTENANCE_CONFIRMATION_EXPIRED'))
                    event(config, 'MAINTENANCE_CONFIRMATION_EXPIRED')
                    break
            point = time.monotonic()
            require(point-previous < 2.5, 'critical telemetry stale')
            require(abs(time.time()-point-wall_offset)<2.5,'clock stepped relative to monotonic campaign time')
            previous = point
            sample = monitor.sample(monitor.temperatures())
            current = read(Path(config['state_root'])/'state.json')
            if config['profile']['mode']=='bounded':
                if current['end_utc_ms'] is None:
                    require(time.time()-datetime.datetime.fromisoformat(current['authorized_at']).timestamp() < 300,
                            'campaign failed to establish native acquisition window')
                else:
                    boot=Path('/proc/sys/kernel/random/boot_id').read_text().strip()
                    remaining=(current['end_monotonic']-time.monotonic()) if current['boot_id']==boot else (current['end_utc_ms']/1000-time.time())
                    require(remaining >= -(config['profile']['finalization_seconds']+150),'independent campaign hard deadline')
            event(config, 'THERMAL_SAMPLE', sample=sample)
            notify('WATCHDOG=1')
            STOP.wait(1)
        if errors: raise RuntimeError(errors[0])
    except BaseException as error:
        STOP.set()
        # Stop first. Evidence I/O must never defer stopping acquisition.
        subprocess.run(['systemctl','stop','--no-block',TARGET], timeout=3, check=False, env=child_environment())
        try:
            atomic_save(Path(config['state_root'])/'SAFETY-STOP.json', dict(at=now(), reason=str(error)))
            event(config, 'CAMPAIGN_ABORT', reason=str(error))
        finally:
            raise
    finally:
        STOP.set()
        # Retain supervision through the native drain. Missing telemetry remains
        # a failure, and cannot delay the independent 150s cgroup fallback.
        subprocess.run(['systemctl','stop','--no-block',TARGET], timeout=3, check=False, env=child_environment())
        until=time.monotonic()+150
        while time.monotonic()<until:
            state=properties(TARGET)
            if state['MainPID']==state['ControlPID']=='0' and not state['ControlGroup']:break
            try: event(config,'CLEANUP_TELEMETRY',sample=monitor.sample(monitor.temperatures()))
            except Exception: pass  # Original failure is retained, workload already stopping.
            notify('WATCHDOG=1');time.sleep(.5)
        else:
            subprocess.run(['systemctl','kill','--kill-whom=all','--signal=SIGKILL',TARGET],timeout=3,check=False,env=child_environment())
        if thread: thread.join(timeout=5)
        marker=Path(config['state_root'])/'SAFETY-STOP.json'
        if marker.exists():
            final_state=read(Path(config['state_root'])/'state.json')
            reason=read(marker)['reason']
            final_state['status']='STOPPED' if reason=='OPERATOR_STOP' else 'MAINTENANCE_DUE' if reason=='MAINTENANCE_CONFIRMATION_EXPIRED' else 'FAILED'
            final_state['stopped_at']=now()
            atomic_save(Path(config['state_root'])/'state.json',final_state)
            event(config,'CAMPAIGN_STOPPED_OPERATIONAL',reason=reason)
        for fd in monitor.fds.values(): os.close(fd)


def authorize(config, hours=168, reason='Operator confirmed continuous acquisition and bounded maintenance deferral'):
    require(os.geteuid()==0, 'administrator identity required')
    require(properties(TARGET)['MainPID']=='0' and properties(GUARD)['ActiveState'] in ('inactive','failed'), 'services must be stopped')
    require(not Path(config['authorization']).exists(), 'authorization is single-use')
    require(not (Path(config['state_root'])/'state.json').exists(), 'campaign already initialized')
    if config['profile']['mode']=='continuous':
        lease.issue(config['config_path'], hours, reason)
    boot = Path('/proc/sys/kernel/random/boot_id').read_text().strip()
    identity = uuid.uuid4().hex
    state = dict(status='AUTHORIZED', authorization_id=identity, boot_id=boot, authorized_at=now(),
                 end_utc_ms=None, end_monotonic=None,
                 owner_recoveries=0, segments=[], last_observation=None)
    atomic_save(Path(config['state_root'])/'state.json', state)
    atomic_save(Path(config['authorization']), dict(authorization_id=identity, campaign_sha256=digest(config['config_path']),
                                            authorized_at=state['authorized_at'], mode=config['profile']['mode'],
                                            maintenance_review=dict(boot_id=boot,until_monotonic=time.monotonic()+config['profile'].get('maintenance_renewal',{}).get('review_max_days',7)*86400)))
    event(config, 'OPERATOR_AUTHORIZATION', authorization_id=identity, mode=config['profile']['mode'])
    execute(['systemctl','enable',GUARD])
    execute(['systemctl','start',GUARD])


def stop(config):
    require(os.geteuid()==0,'administrator identity required')
    with activation_lock(config):
        atomic_save(Path(config['state_root'])/'SAFETY-STOP.json',dict(at=now(),reason='OPERATOR_STOP'))
        state_path=Path(config['state_root'])/'state.json'
        if state_path.exists():
            state=read(state_path);state['status']='STOPPED';atomic_save(state_path,state)
        event(config,'OPERATOR_STOP')
    execute(['systemctl','disable',GUARD])
    if config.get('supplementary_derivatives'):
        execute(['systemctl','stop',GUARD,'microstructure-derivatives.service'],330)
    else:
        execute(['systemctl','stop',GUARD],180)
    execute(['systemctl','stop',TARGET],180)


def review_maintenance(config,days,reason):
    require(os.geteuid()==0,'administrator identity required')
    settings=config['profile'].get('maintenance_renewal')
    require(settings and type(days) is int and 1 <= days <= settings['review_max_days'],'invalid maintenance review horizon')
    require(reason.strip() and len(reason)<=500,'explicit security review reason required')
    with activation_lock(config):
        require(not STOP.is_set() and not (Path(config['state_root'])/'SAFETY-STOP.json').exists(),'stopped campaign cannot be reviewed')
        confirmed_window(config)
        renewal_admission(config)
        auth=trusted(config['authorization'])
        require(auth['campaign_sha256']==digest(config['config_path']),'review configuration drift')
        value=dict(boot_id=Path('/proc/sys/kernel/random/boot_id').read_text().strip(),until_monotonic=time.monotonic()+days*86400)
        event(config,'OPERATOR_SECURITY_MAINTENANCE_REVIEW',reason=reason,**value)
        auth['maintenance_review']=value
        atomic_save(Path(config['authorization']),auth)
        print(json.dumps(dict(result='REVIEW_RECORDED',lease_extended=False,**value)))


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('operation', choices=('guard','admit','authorize','stop','renew','review','status'))
    parser.add_argument('--config', required=True, type=Path)
    parser.add_argument('--hours',type=int,default=168)
    parser.add_argument('--days',type=int,default=28)
    parser.add_argument('--reason',default='Operator confirmed the next bounded maintenance window')
    args=parser.parse_args(); config=trusted(args.config)
    require(str(args.config)==config['config_path'], 'campaign path mismatch')
    profile(config['profile'])
    if args.operation=='status':
        window=lease.read_window()
        timing={} if not window else dict(stop_at_utc=datetime.datetime.fromtimestamp(window['expires_unix']-lease.DRAIN,datetime.timezone.utc).isoformat(),
            maintenance_release_at_utc=datetime.datetime.fromtimestamp(window['expires_unix'],datetime.timezone.utc).isoformat(),
            capture_cutoff_at_utc=datetime.datetime.fromtimestamp(window['expires_unix']-lease.DRAIN-config['profile']['finalization_seconds']-150,datetime.timezone.utc).isoformat())
        print(json.dumps(dict(campaign_id=config['campaign_id'],profile=config['profile'],
                              lease=window,deadlines=timing,guard=properties(GUARD),collector=properties(TARGET)),indent=2));return
    if args.operation=='review':
        review_maintenance(config,args.days,args.reason);return
    if args.operation=='renew':
        print(json.dumps(renew(config,args.hours,args.reason),indent=2))
        return
    if args.operation=='authorize':
        authorize(config,args.hours,args.reason);return
    if args.operation=='guard':
        with locked(Path(config['state_root'])/'guard-lock') as acquired:
            require(acquired,'campaign already owned'); guard(config)
    else:
        {'admit':admit,'authorize':authorize,'stop':stop}[args.operation](config)


if __name__=='__main__': main()

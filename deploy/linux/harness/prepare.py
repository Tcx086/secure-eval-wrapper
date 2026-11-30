"""Install reboot-volatile, disabled Canary units; never starts any service."""
import datetime
import grp
import hashlib
import json
import os
from pathlib import Path
import pwd
import shutil
import subprocess
import uuid

HERE = Path(__file__).resolve().parent
SHA = os.environ['CANARY_RELEASE_SHA']
assert len(SHA) == 40 and set(SHA) <= set('0123456789abcdef')
REPO = '/opt/microstructure-candidates/' + SHA


def production_snapshot():
    paths = [Path('/etc/microstructure/collector.json'), Path('/etc/microstructure/collector.env'),
             Path('/etc/systemd/system/microstructure-collector.service')]
    paths += sorted(Path('/etc/systemd/system/microstructure-collector.service.d').glob('*'))
    return {str(p): hashlib.sha256(p.read_bytes()).hexdigest() for p in paths if p.is_file()}


def write(path, value):
    with path.open('x') as out:
        out.write(value if isinstance(value, str) else json.dumps(value, indent=2) + '\n')
    path.chmod(0o644)


def units(base, name, evidence, config, *, dummy=False):
    target = name + '.service'
    guard = name + '-guard.service'
    guard_config = base / (name + '-guard.json')
    unit_root = Path('/run/systemd/system')
    duration = config.get('duration_seconds', 60 if dummy else 120)
    grace = 1 if dummy else 120
    lifecycle = duration + grace + 30
    power = json.loads((base/'power-baseline.json').read_text())
    cfg = dict(target=target, evidence=str(evidence), repo=REPO, power_baseline=power, **config)
    cfg['duration_seconds'] = duration
    cfg['shutdown_seconds'] = grace
    cfg['cooldown_seconds'] = 0 if dummy else 30
    if not dummy:
        cfg['capture_window'] = str(base / 'capture-window.json')
    cfg['temperature_policy'] = 'MONITOR_ONLY_NO_SOFTWARE_TEMPERATURE_CUTOFF'
    write(guard_config, cfg)
    write(unit_root / guard, f'''[Unit]
Description=Independent thermal guard for {target}
[Service]
Type=notify
NotifyAccess=main
ExecStart=/usr/bin/python3 -B {base}/guard.py watch {guard_config}
ExecStopPost=/usr/bin/python3 -B {base}/guard.py stop {guard_config}
WatchdogSec=2s
WatchdogSignal=SIGKILL
TimeoutStartSec=5s
TimeoutStopSec=2s
RuntimeMaxSec={lifecycle+60}s
Restart=no
KillMode=control-group
KillSignal=SIGKILL
SendSIGKILL=yes
LimitCORE=0
UMask=0077
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=yes
ReadWritePaths={evidence} /sys/fs/cgroup
''')
    if dummy:
        start = f'/usr/bin/python3 -B {base}/dummy.py {config["dummy_root"]}'
        writable = f'{config["dummy_root"]} {evidence}'
        condition = ''
        env = ''
        claim = ''
        finalize = ''
    else:
        collector = json.loads(Path(config['collector_config']).read_text())
        start = f'{collector["python"]} -B {REPO}/runtime/scripts/linux_collector.py run --config {config["collector_config"]}'
        writable = ' '.join(collector[k] for k in ('runtime_root', 'temporary_root', 'factual_root', 'staging_root', 'dataset_root')) + ' ' + str(evidence)
        condition = f'ConditionPathExists={base}/EXPLICIT-LIVE-APPROVAL\n'
        env = f'Environment=GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=safe.directory GIT_CONFIG_VALUE_0={REPO} MICROSTRUCTURE_ROLE=COLLECTOR PYTHONDONTWRITEBYTECODE=1 PYTHONNOUSERSITE=1 TSX_DISABLE_CACHE=1 GIT_OPTIONAL_LOCKS=0 COLLECTOR_CONFIG={config["collector_config"]} MICROSTRUCTURE_CANARY_WINDOW={base}/capture-window.json\n'
        claim = f'ExecStartPre=+/usr/bin/python3 -B {base}/guard.py claim {guard_config}\n'
        finalize = f'ExecStopPost={collector["python"]} -B {REPO}/runtime/scripts/linux_collector.py finalize --config {config["collector_config"]}\n'
    isolated = json.loads((base/'collector.json').read_text())
    hot = Path(isolated['hot_root'])
    blocked = [str(p) for p in hot.iterdir() if p.name != 'canaries']
    blocked += [str(p) for p in (hot/'canaries').iterdir() if p.name != isolated['run_id']]
    writable = ' '.join(p for p in writable.split() if not Path(p).is_relative_to(hot)) + ' ' + str(hot)
    if not dummy: writable += ' ' + str(base)
    inaccessible = ' '.join(blocked)
    write(unit_root / target, f'''[Unit]
Description=One-shot bounded Collector Canary {name}
BindsTo={guard}
After={guard} srv-microstructure-hot.mount
RequiresMountsFor=/srv/microstructure/hot
AssertPathIsMountPoint=/srv/microstructure/hot
{condition}[Service]
Type=exec
User=microstructure
Group=microstructure
WorkingDirectory={REPO}
{env}{claim}ExecStart={start}
StandardOutput=append:{evidence}/collector.stdout.log
StandardError=append:{evidence}/collector.stderr.log
{finalize}ExecStopPost=+/usr/bin/python3 -B {base}/guard.py record {guard_config}
RuntimeMaxSec={lifecycle+5}s
RuntimeRandomizedExtraSec=0
TimeoutStartSec=5s
TimeoutStopSec=150s
KillMode=mixed
KillSignal=SIGTERM
FinalKillSignal=SIGKILL
SendSIGKILL=yes
Restart=no
LimitCORE=0
LimitNOFILE=65536
UMask=0077
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=yes
ProtectControlGroups=yes
Delegate=no
PrivateTmp=yes
InaccessiblePaths={inaccessible}
ReadWritePaths={writable}
''')
    if dummy:
        path = unit_root / target
        data = path.read_text().replace('TimeoutStopSec=150s', 'TimeoutStopSec=5s')

        path.write_text(data)
    return dict(target=target, guard=guard, guard_config=str(guard_config), evidence=str(evidence))


def main():
    assert os.geteuid() == 0
    state = subprocess.check_output(['systemctl', 'show', 'microstructure-collector.service', '-p', 'MainPID,ControlPID,ActiveState,UnitFileState'], text=True)
    assert all(x in state.splitlines() for x in ('MainPID=0', 'ControlPID=0', 'ActiveState=inactive', 'UnitFileState=disabled'))
    run_id = 'canary2m-' + SHA[:8] + '-' + datetime.datetime.now(datetime.timezone.utc).strftime('%Y%m%dT%H%M%SZ') + '-' + uuid.uuid4().hex[:8]
    base = Path('/run') / run_id
    local = Path('/var/lib/microstructure-canaries') / run_id
    hot = Path('/srv/microstructure/hot/canaries') / run_id
    for parent in (local.parent, hot.parent):
        parent.mkdir(mode=0o755, exist_ok=True)
        assert parent.stat().st_uid == 0 and not parent.stat().st_mode & 0o022
    for path in (base, local, hot):
        path.mkdir(mode=0o755)
    uid = pwd.getpwnam('microstructure').pw_uid
    gid = grp.getgrnam('microstructure').gr_gid
    readers = grp.getgrnam('microstructure-readers').gr_gid
    collector = json.loads(Path('/etc/microstructure/collector.json').read_text())
    collector.update(run_id=run_id, duration_ms=120000, shutdown_seconds=120,
                     service_unit=run_id+'.service', expected_commit=SHA, producer_barrier_schema="v2-producer-barrier-v2",
                     runtime_root=str(local/'runtime'), temporary_root=str(local/'tmp'),
                     factual_root=str(hot/'factual'), staging_root=str(hot/'staging'), dataset_root=str(hot/'published'))
    for key in ('runtime_root', 'temporary_root', 'factual_root', 'staging_root', 'dataset_root'):
        path = Path(collector[key]); path.mkdir(mode=0o750 if key == 'dataset_root' else 0o700)
        os.chown(path, uid, readers if key == 'dataset_root' else gid)
    evidence = local/'evidence'; evidence.mkdir(mode=0o755)
    for name in ('guard.py', 'dummy.py'):
        shutil.copyfile(HERE/name, base/name); (base/name).chmod(0o644)
    write(base/'collector.json', collector)
    power = {}
    for name in ('intel-rapl:0','intel-rapl-mmio:0'):
        zone=Path('/sys/class/powercap')/name
        power[name]={n:(zone/n).read_text().strip() for n in ('enabled','constraint_0_power_limit_uw','constraint_1_power_limit_uw','constraint_0_time_window_us','constraint_1_time_window_us')}
    power['no_turbo']=Path('/sys/devices/system/cpu/intel_pstate/no_turbo').read_text().strip()
    fd=os.open('/dev/cpu/0/msr',os.O_RDONLY)
    try: power['msr_610']=int.from_bytes(os.pread(fd,8,0x610),'little')
    finally: os.close(fd)
    write(base/'power-baseline.json',power)
    write(HERE/'power-baseline.json',power)
    info = units(base, run_id, evidence, dict(collector_config=str(base/'collector.json')))
    info.update(run_id=run_id, base=str(base), local=str(local), hot=str(hot),
                production_before=production_snapshot(), approval_present=False)
    write(HERE/'prepared.json', info)
    write(evidence/'prepared.json', info)
    subprocess.run(['systemctl', 'daemon-reload'], check=True)
    print(json.dumps(info, indent=2))


if __name__ == '__main__':
    main()

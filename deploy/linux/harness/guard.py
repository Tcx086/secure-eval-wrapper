"""One-shot Canary guard. No market imports, credentials, or hardware writes."""
import datetime
import errno
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import time


def event(config, kind, **fields):
    value = dict(event=kind, monotonic=time.monotonic(),
                 at=datetime.datetime.now(datetime.timezone.utc).isoformat(), **fields)
    name = 'collector-performance.jsonl' if kind == 'COLLECTOR_PERFORMANCE' else 'operations.jsonl' if kind == 'OPERATIONS' else 'guard.jsonl'
    with open(Path(config['evidence']) / name, 'a') as out:
        out.write(json.dumps(value) + '\n')


def kill_group(config):
    group = Path('/sys/fs/cgroup/system.slice') / config['target']
    try:
        (group / 'cgroup.kill').write_text('1')
    except FileNotFoundError:
        if group.exists():
            raise
    except Exception:
        subprocess.run(['systemctl', 'kill', '--kill-whom=all', '--signal=SIGKILL',
                        config['target']], timeout=.5, check=True)


def notify(message):
    address = os.environ['NOTIFY_SOCKET']
    if address.startswith('@'):
        address = '\0' + address[1:]
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
        sock.settimeout(.2)
        sock.connect(address)
        sock.sendall(message.encode())


class ThermalTrip(RuntimeError):
    def __init__(self, sample):
        super().__init__('CPU_AT_OR_ABOVE_95C')
        self.sample = sample


class Telemetry:
    """Read-only MSR/sysfs counters; the first sample establishes baselines."""
    def __init__(self, config):
        self.config = config
        self.fault_file = Path(config['fault_file']) if config.get('fault_file') else None
        self.cpus = sorted(int(p.name[3:]) for p in Path('/sys/devices/system/cpu').glob('cpu[0-9]*') if p.name == 'cpu0' or not (p/'online').exists() or (p/'online').read_text().strip() == '1')
        self.fds = {c: os.open(f'/dev/cpu/{c}/msr', os.O_RDONLY) for c in self.cpus}
        self.zones = [Path('/sys/class/powercap') / n for n in ('intel-rapl:0', 'intel-rapl-mmio:0')]
        self.targets = {c: (self.msr(c, 0x1a2) >> 16) & 255 for c in self.cpus}
        if not all(0 < v <= 125 for v in self.targets.values()):
            raise RuntimeError('INVALID_TJMAX')
        self.previous = None
        self.baseline = None
        self.expected_power = config['power_baseline']
        self.topology = {str(c): {n: (Path(f'/sys/devices/system/cpu/cpu{c}/topology')/n).read_text().strip() for n in ('physical_package_id','core_id')} for c in self.cpus}
        if len({t['physical_package_id'] for t in self.topology.values()}) != 1:
            raise RuntimeError('UNEXPECTED_PACKAGE_TOPOLOGY')

    def fault(self):
        return self.fault_file.read_text().strip() if self.fault_file else 'ok'

    def msr(self, cpu, register):
        raw = os.pread(self.fds[cpu], 8, register)
        if len(raw) != 8:
            raise RuntimeError('MSR_READ_FAILED')
        return int.from_bytes(raw, 'little')

    def temperatures(self):
        # Check every valid hot reading immediately, before unrelated telemetry.
        values, registers, invalid = {}, {}, []
        fault = self.fault()
        for label, cpu, reg in [('package',0,0x1b1)] + [(str(c),c,0x19c) for c in self.cpus]:
            raw = self.msr(cpu, reg)
            if fault == 'invalid':
                raw = 0
            registers[label] = raw
            if raw & (1 << 31):
                value = self.targets[cpu] - ((raw >> 16) & 127)
                values[label] = value
                if not 0 < value <= 125:
                    invalid.append(label)
            else:
                invalid.append(label)
        if fault in ('95','core95','98','core98'):
            values['0' if fault.startswith('core') else 'package'] = int(fault.removeprefix('core'))
        if invalid:
            raise RuntimeError('INVALID_TEMPERATURE:' + ','.join(invalid))
        if fault in ('missing','error'):
            raise RuntimeError('INJECTED_TELEMETRY_' + fault.upper())
        if fault == '94':
            values['package'] = 94
        return dict(cpu_c=values, thermal_status_raw=registers,
                    thermal_active={k:bool(v & 1) for k,v in registers.items()},
                    thermal_sticky={k:bool(v & 2) for k,v in registers.items()})

    def sample(self, thermal):
        limits = {z.name:{n:(z/n).read_text().strip() for n in ('enabled','constraint_0_power_limit_uw','constraint_1_power_limit_uw','constraint_0_time_window_us','constraint_1_time_window_us')} for z in self.zones}
        limits['no_turbo'] = Path('/sys/devices/system/cpu/intel_pstate/no_turbo').read_text().strip()
        limits['msr_610'] = self.msr(0,0x610)
        if limits != self.expected_power:
            raise RuntimeError('POWER_CONFIGURATION_CHANGED')
        if not all(self.msr(c, 0x1a0) & 8 for c in self.cpus):
            raise RuntimeError('THERMAL_PROTECTION_DISABLED')
        throttle = {str(c):{n:int((Path(f'/sys/devices/system/cpu/cpu{c}/thermal_throttle')/n).read_text()) for n in ('package_throttle_count','core_throttle_count','package_throttle_total_time_ms','core_throttle_total_time_ms')} for c in self.cpus}
        if self.fault() == 'throttle':
            throttle['0']['core_throttle_count'] += 1
        energy = int((self.zones[0]/'energy_uj').read_text())
        energy_time = time.monotonic()
        energy_range = int((self.zones[0]/'max_energy_range_uj').read_text())
        counters = {str(c):dict(aperf=self.msr(c,0xe8),mperf=self.msr(c,0xe7),tsc=self.msr(c,0x10),at=time.monotonic()) for c in self.cpus}
        ticks = {}
        for line in Path('/proc/stat').read_text().splitlines():
            fields=line.split()
            if fields and (fields[0]=='cpu' or fields[0][3:].isdigit() and fields[0].startswith('cpu')):
                v=list(map(int,fields[1:9])); ticks[fields[0]]=dict(total=sum(v), idle=v[3]+v[4])
        now=time.monotonic()
        if now-energy_time > .5:
            raise RuntimeError('TELEMETRY_READ_TOO_SLOW')
        power,dt,frequency,util = None,None,{},{}
        if self.previous:
            old=self.previous
            dt=energy_time-old['energy_time']
            if self.fault()=='stale' or not 0 < dt < 2.5:
                raise RuntimeError('TELEMETRY_STALE')
            delta=(energy-old['energy']) % energy_range
            power=delta / 1e6 / dt
            if not 0 <= power < 1000:
                raise RuntimeError('INVALID_ENERGY_DELTA')
            for c,v in counters.items():
                prior=old['counters'][c]; elapsed=v['at']-prior['at']
                da=v['aperf']-prior['aperf']; dm=v['mperf']-prior['mperf']; ds=v['tsc']-prior['tsc']
                if min(da,dm,ds)<0 or ds==0 or not 0<elapsed<2.5 or (dm==0 and da!=0):
                    raise RuntimeError('INVALID_FREQUENCY_COUNTERS')
                busy_mhz=(ds/elapsed/1e6)*da/dm if dm else None
                frequency[c]=dict(busy_mhz=busy_mhz,average_mhz=da/elapsed/1e6,
                                  c0_percent=100*dm/ds,aperf_delta=da,mperf_delta=dm,tsc_delta=ds,interval_s=elapsed)
                if busy_mhz is not None and not 0<=busy_mhz<10000:
                    raise RuntimeError('INVALID_EFFECTIVE_FREQUENCY')
            for c,v in ticks.items():
                total=v['total']-old['ticks'][c]['total']; idle=v['idle']-old['ticks'][c]['idle']
                if total<=0 or not 0<=idle<=total:
                    raise RuntimeError('INVALID_UTILIZATION')
                util[c]=100*(total-idle)/total
        self.previous=dict(energy=energy,energy_time=energy_time,counters=counters,ticks=ticks)
        changes = {} if self.baseline is None else {c:{k:v-self.baseline[c][k] for k,v in vals.items()} for c,vals in throttle.items()}
        self.baseline=throttle
        return dict(**thermal, power_w=power,interval_s=dt,energy_uj=energy,
                    energy_monotonic=energy_time,max_energy_range_uj=energy_range,
                    frequency=frequency,utilization_pct=util,counters=counters,
                    throttle=throttle,throttle_delta=changes,
                    new_throttling=any(v!=0 for x in changes.values() for v in x.values()),
                    limits=limits)


def performance(config):
    if not config.get('collector_config'):
        return
    if not hasattr(performance, 'root'):
        c = json.loads(Path(config['collector_config']).read_text())
        performance.root = Path(c['factual_root']) / c['run_id']
    try:
        source = json.loads((performance.root/'trade-state/source-telemetry.json').read_text())
        age = (datetime.datetime.now(datetime.timezone.utc)-datetime.datetime.fromisoformat(source['observed_at'].replace('Z','+00:00'))).total_seconds()
        event(config,'COLLECTOR_PERFORMANCE',source=source,snapshot_age_seconds=age)
    except (OSError,ValueError,KeyError) as error:
        event(config,'COLLECTOR_PERFORMANCE',unavailable=type(error).__name__)



def cooldown_summary(rows, start, clean, monitoring_end):
    kind='TEMPERATURE_READING' if any(r['event']=='TEMPERATURE_READING' for r in rows) else 'SAMPLE'
    readings=[dict(monotonic=r['monotonic'],at=r['at'],c=max(r['cpu_c'].values()))
              for r in rows if r['event']==kind and start<=r['monotonic']<=monitoring_end]
    run=[r for r in readings if clean is not None and r['monotonic']<=clean]
    if not run:
        return dict(status='UNAVAILABLE',reason='NO_RUN_OR_CLEAN_BOUNDARY')
    peak=max(r['c'] for r in readings)
    # Latest occurrence avoids reporting recovery followed by another equal peak.
    top=next(r for r in reversed(readings) if r['c']==peak)
    after=[r for r in readings if r['monotonic']>=top['monotonic']]
    if any(b['monotonic']-a['monotonic']>2.5 for a,b in zip(after,after[1:])):
        return dict(status='UNAVAILABLE',reason='THERMAL_OBSERVATION_GAP',peak_c=peak,peak_at=top['at'])
    result=dict(status='OBSERVED',peak_scope='CAPTURE_THROUGH_POST_CLEANUP_OBSERVATION',peak_c=peak,peak_at=top['at'],peak_monotonic=top['monotonic'],
                observation_after_peak_seconds=monitoring_end-top['monotonic'],
                post_cleanup_observation_seconds=max(0,monitoring_end-clean),sampling_seconds=.2 if kind=='TEMPERATURE_READING' else 1,
                threshold_purpose='OBSERVATION_ONLY_NO_THERMAL_POLICY_CHANGE',drops={})
    for drop in (5,10):
        target=peak-drop
        crossing=next((r for r in after if r['c']<=target),None)
        # Sustained recovery requires every sampled reading to remain below for >=5s.
        sustained=None; beginning=None
        for r in after:
            if r['c']>target: beginning=None
            else:
                if beginning is None: beginning=r
                if r['monotonic']-beginning['monotonic']>=5:
                    sustained=beginning; break
        result['drops'][str(drop)]=dict(target_c=target,
            first_crossing_seconds=None if crossing is None else crossing['monotonic']-top['monotonic'],
            sustained_5s_start_seconds=None if sustained is None else sustained['monotonic']-top['monotonic'],
            status='REACHED' if sustained else 'NOT_REACHED_WITHIN_OBSERVATION')
    return result

def cgroup_pids(group):
    pids=set()
    for path in group.rglob('cgroup.procs'):
        try:
            pids.update(map(int,path.read_text().split()))
        except OSError as error:
            # A removed cgroup can return ENODEV through an already-open file.
            # Only tolerate a confirmed disappearing path; other failures abort.
            if error.errno not in (errno.ENOENT,errno.ENODEV) or path.exists():
                raise
    return pids


def main(config):
    group=Path('/sys/fs/cgroup/system.slice')/config['target']
    monitor=Telemetry(config)
    event(config,'SENSOR_TOPOLOGY',topology=monitor.topology,critical_stale_seconds=2.5)
    first_seen=None; ready=False; next_sample=0.; previous_pids=set(); clean_at=None; window=None
    warning_start=None; warning_seconds=0.; last_loop=time.monotonic(); deadline_sent=False; hard_sent=False; high_start=None; peak=0
    while True:
        now=time.monotonic()
        if now-last_loop>2.5:
            raise RuntimeError('TEMPERATURE_TELEMETRY_STALE')
        last_loop=now
        thermal=monitor.temperatures()
        event(config,'TEMPERATURE_READING',cpu_c=thermal['cpu_c'])
        hot=max(thermal['cpu_c'].values())>=90
        if hot and warning_start is None:
            warning_start=now; event(config,'WARNING_START',**thermal)
        elif not hot and warning_start is not None:
            elapsed=now-warning_start; warning_seconds+=elapsed; warning_start=None
            event(config,'WARNING_END',duration_seconds=elapsed,**thermal)
        current_max=max(thermal['cpu_c'].values())
        if current_max>peak:
            peak=current_max
            if peak>=95: event(config,'TEMPERATURE_PEAK',**thermal)
        above95=current_max>=95
        if above95 and high_start is None:
            high_start=now; event(config,'HOT95_START',**thermal)
        elif not above95 and high_start is not None:
            event(config,'HOT95_END',duration_seconds=now-high_start,**thermal); high_start=None
        pids=set()
        if group.exists():
            pids=cgroup_pids(group)
        if pids and first_seen is None:
            first_seen=now; event(config,'TARGET_FIRST_SEEN',pids=sorted(pids))
        if config.get('capture_window') and window is None and Path(config['capture_window']).exists():
            window=json.loads(Path(config['capture_window']).read_text())
            if window['duration_ms'] != config['duration_seconds']*1000 or window['target'] != config['target']:
                raise RuntimeError('CAPTURE_WINDOW_MISMATCH')
            event(config,'CAPTURE_WINDOW',**window)
        capture_end=window['deadline_monotonic'] if window else (first_seen+config['duration_seconds'] if first_seen is not None else None)
        if capture_end is not None and now>=capture_end and not deadline_sent and not config.get('test_systemd_deadline_only'):
            if config.get('capture_window') and window is None:
                raise RuntimeError('CAPTURE_WINDOW_MISSING')
            stopped=subprocess.run(['systemctl','kill','--kill-whom=main','--signal='+('SIGUSR2' if window else 'SIGTERM'),config['target']],timeout=.5)
            if stopped.returncode and subprocess.check_output(['systemctl','show',config['target'],'-p','MainPID','--value'],text=True,timeout=.5).strip()!='0':
                stopped.check_returncode()
            event(config,'GUARD_DEADLINE', action=('PLANNED_CAPTURE_DEADLINE' if window else 'OWNER_TERM_GRACEFUL_DRAIN') if not stopped.returncode else 'OWNER_ALREADY_EXITED'); deadline_sent=True
        if first_seen is not None and now>=min(first_seen, window['start_monotonic'] if window else first_seen)+config['duration_seconds']+config['shutdown_seconds']+30 and not config.get('test_systemd_deadline_only'):
            kill_group(config)
            if not hard_sent:
                event(config,'GUARD_HARD_DEADLINE', action='FINAL_LIFECYCLE_CGROUP_KILL'); hard_sent=True
        if now>=next_sample:
            sample=monitor.sample(thermal)
            event(config,'SAMPLE',**sample,warning_seconds=warning_seconds+(now-warning_start if warning_start is not None else 0))
            event(config,'OPERATIONS',pids=sorted(pids),exited_pids=sorted(previous_pids-pids),elapsed_seconds=now-first_seen if first_seen else 0)
            performance(config)
            previous_pids=pids; next_sample=now+1.
            if not ready and sample['power_w'] is not None:
                subprocess.run(['systemctl','is-active','--quiet','thermald.service'],timeout=.5,check=True)
                event(config,'READY',pid=os.getpid(),cgroup=Path('/proc/self/cgroup').read_text().strip())
                notify('READY=1\nWATCHDOG=1'); ready=True
        if first_seen is not None and not group.exists():
            # The cgroup can vanish before systemd starts ExecStopPost.
            state=dict(x.split('=',1) for x in subprocess.check_output(['systemctl','show',config['target'],'-p','MainPID,ControlPID,ActiveState'],text=True,timeout=.5).splitlines())
            if state['MainPID']==state['ControlPID']=='0' and state['ActiveState'] in ('inactive','failed'):
                if clean_at is None:
                    clean_at=now
                    event(config,'TARGET_CLEAN',warning_seconds=warning_seconds+(now-warning_start if warning_start is not None else 0))
                if now-clean_at>=config.get('cooldown_seconds',0):
                    event(config,'COOLDOWN_COMPLETE',observed_seconds=now-clean_at)
                    return
        elif clean_at is not None and pids:
            raise RuntimeError('TARGET_REAPPEARED_DURING_COOLDOWN')
        if ready:
            notify('WATCHDOG=1')
        time.sleep(.2)


if __name__ == '__main__':
    cfg = json.loads(Path(sys.argv[2]).read_text())
    if sys.argv[1] == 'kill':
        kill_group(cfg)  # ExecStop includes itself: no work follows this call.
    elif sys.argv[1] == 'stop':
        kill_group(cfg)  # Independent of logging, telemetry and the failed guard.
        event(cfg, 'GUARD_STOP', service_result=os.environ.get('SERVICE_RESULT'),
              exit_code=os.environ.get('EXIT_CODE'), exit_status=os.environ.get('EXIT_STATUS'))
    elif sys.argv[1] == 'claim':
        approval = Path(sys.argv[2]).parent / 'EXPLICIT-LIVE-APPROVAL'
        assert approval.is_file() and not approval.is_symlink()
        assert approval.stat().st_uid == 0 and not approval.stat().st_mode & 0o022
        assert approval.read_text().strip() == cfg['target']
        with (Path(cfg['evidence']) / 'STARTED-ONCE').open('x') as marker:
            marker.write(datetime.datetime.now(datetime.timezone.utc).isoformat() + '\n')
        if cfg.get('capture_window'):
            c=json.loads(Path(cfg['collector_config']).read_text())
            start=time.monotonic(); epoch=time.time()
            window=dict(run_id=c['run_id'],target=cfg['target'],duration_ms=c['duration_ms'],
                        start_monotonic=start,deadline_monotonic=start+c['duration_ms']/1000,
                        deadline_ms=int(epoch*1000)+c['duration_ms'],
                        boot_id=Path('/proc/sys/kernel/random/boot_id').read_text().strip())
            with Path(cfg['capture_window']).open('x') as out:
                out.write(json.dumps(window)+'\n')
                out.flush(); os.fsync(out.fileno()); os.fchmod(out.fileno(),0o444)
        event(cfg, 'ONE_SHOT_CLAIMED')
    elif sys.argv[1] == 'record':
        event(cfg, 'STOP_POST_STARTED')
        finalizer = 0 if cfg.get('collector_config') else None
        if finalizer is not None:
            # systemd skips this command if the preceding native finalizer failed.
            with (Path(cfg['evidence'])/'finalizer.json').open('x') as out:
                out.write(json.dumps(dict(returncode=0, classification='NATIVE_EXEC_STOP_POST_COMPLETED'))+'\n')
        if cfg.get('test_cleanup_stall'):
            time.sleep(30)
        event(cfg, 'COLLECTOR_STOP_POST', service_result=os.environ.get('SERVICE_RESULT'),
              exit_code=os.environ.get('EXIT_CODE'), exit_status=os.environ.get('EXIT_STATUS'),
              finalizer_exit=finalizer, classification='OPERATIONAL_ONLY_NO_CERTIFICATION_CLAIM')
    else:
        try:
            main(cfg)
        except BaseException as error:
            kill_group(cfg)  # Stop first, including on sensor/logging/notification failures.
            event(cfg, 'THERMAL_ABORT' if isinstance(error, ThermalTrip) else 'GUARD_ABORT', reason=str(error), **(error.sample if isinstance(error, ThermalTrip) else {}))
            raise

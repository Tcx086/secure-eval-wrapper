"""Dashboard-only, read-only Linux observer; writes exclusively to its state directory.

No capture lifecycle handles, native locks, configuration writes or market-row reads.
Run once from a timer. Directory allocation scans are low priority, bounded, and
cached independently of the fast host sample. No network requests are made.
"""
import argparse
import datetime
import json
import os
import re
import stat
import subprocess
import tempfile
import time
from pathlib import Path


def stamp():
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def read_json(path, limit=262144):
    with Path(path).open('rb') as stream:
        value = stream.read(limit + 1)
    if len(value) > limit:
        raise ValueError('JSON_LIMIT')
    return json.loads(value)


def atomic_json(path, value):
    path = Path(path)
    with tempfile.NamedTemporaryFile(mode='w', dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            json.dump(value, stream, separators=(',', ':'), allow_nan=False)
            stream.write('\n')
            stream.flush()
            os.fsync(stream.fileno())
            os.fchmod(stream.fileno(), 0o644)
        except BaseException:
            temporary.unlink(missing_ok=True)
            raise
    temporary.replace(path)


def command(args, timeout=2):
    return subprocess.check_output(args, text=True, timeout=timeout,
                                   stderr=subprocess.DEVNULL, env={**os.environ, 'LC_ALL': 'C'})


def clock_sample(run=command):
    """Prefer Chrony tracking; kernel synchronization needs no private socket access."""
    try:
        tracking = run(['chronyc', '-n', 'tracking'])
        normal = re.search(r'^Leap status\s*:\s*(.+)$', tracking, re.M)
        offset = re.search(r'^System time\s*:\s*([0-9.]+) seconds (slow|fast)', tracking, re.M)
        return {'state': 'SYNCED' if normal and normal[1].strip() == 'Normal' else 'UNSYNCED',
                           'source': 'chrony tracking', 'offset_seconds': float(offset[1]) * (-1 if offset[2] == 'slow' else 1) if offset else None}
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    try:
        synced = run(['timedatectl', 'show', '-p', 'NTPSynchronized', '--value']).strip()
        if synced in ('yes', 'no'):
            return {'state': 'SYNCED' if synced == 'yes' else 'UNSYNCED',
                    'offset_seconds': None, 'source': 'kernel NTP synchronization'}
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    return {'state': 'UNKNOWN'}


def guard_sample(path, now):
    """Read at most 64 KiB even when the existing guard journal is gigabytes."""
    with Path(path).open('rb') as stream:
        size = os.fstat(stream.fileno()).st_size
        start = max(0, size - 65536)
        stream.seek(start)
        content = stream.read(65536)
    lines = content.split(b'\n')
    # Ignore both a possibly partial first record and an uncommitted trailing row.
    for line in reversed(lines[1:-1] if start else lines[:-1]):
        try:
            row = json.loads(line)
            age = now - datetime.datetime.fromisoformat(row['at']).timestamp()
            if row.get('event') == 'THERMAL_SAMPLE' and 0 <= age <= 10:
                return row
        except (ValueError, KeyError, TypeError):
            pass
    raise ValueError('GUARD_SAMPLE_UNAVAILABLE_OR_STALE')


def memory_sample(path='/proc/meminfo'):
    fields = {}
    for line in Path(path).read_text().splitlines():
        key, value = line.split(':', 1)
        fields[key] = int(value.split()[0]) * 1024
    total, available = fields['MemTotal'], fields['MemAvailable']
    if not 0 <= available <= total or total <= 0:
        raise ValueError('INVALID_MEMORY')
    return {'total_bytes': total, 'available_bytes': available,
            'used_bytes': total - available, 'used_percent': (total - available) / total * 100}


def storage_sample(config, run=command):
    root = config.get('hot_root', '')
    if (root == '/' or not root.startswith('/') or os.path.realpath(root) != root
            or not re.fullmatch(r'[A-Za-z0-9-]+', config.get('hot_uuid', ''))):
        raise ValueError('INVALID_STORAGE_IDENTITY')

    def identity():
        table = run(['findmnt', '-J', '--task', '1', '-M', root,
                     '-o', 'TARGET,SOURCE,UUID,FSTYPE,MAJ:MIN'])
        mounts = json.loads(table)['filesystems']
        if len(mounts) != 1:
            raise ValueError('MOUNT_NOT_FOUND')
        mount = mounts[0]
        device = os.stat('/dev/disk/by-uuid/' + config['hot_uuid'])
        if (mount.get('target') != root or mount.get('uuid') != config['hot_uuid']
                or mount.get('fstype') != config.get('hot_fstype')
                or not stat.S_ISBLK(device.st_mode) or device.st_rdev != os.stat(root).st_dev):
            raise ValueError('MOUNT_IDENTITY_MISMATCH')
        # Include the host mount ID so a remount resets the rolling baseline.
        lines = Path('/proc/1/mountinfo').read_text().splitlines()
        ids = [line.split()[0] for line in lines if line.split()[4] == root]
        if len(ids) != 1:
            raise ValueError('MOUNT_IDENTITY_UNAVAILABLE')
        return ':'.join([ids[0], mount['maj:min'], config['hot_uuid'], root])

    before = identity()
    fs = os.statvfs(root)
    if identity() != before:
        raise ValueError('MOUNT_CHANGED')
    total, free, available = [n * fs.f_frsize for n in (fs.f_blocks, fs.f_bfree, fs.f_bavail)]
    if not 0 <= available <= free <= total or total <= 0:
        raise ValueError('INVALID_STORAGE_CAPACITY')
    return {'state': 'AVAILABLE', 'identity': before, 'mount': root,
            'uuid': config['hot_uuid'], 'fstype': config['hot_fstype'],
            'total_bytes': total, 'used_bytes': total - free, 'available_bytes': available,
            'free_bytes': available, 'reserved_bytes': free - available,
            'utilization_percent': (total - free) / total * 100}


def update_storage_history(state, storage, now):
    same = state.get('storage_identity') == storage['identity']
    if not same:
        state.pop('footprints_at', None)
        state.pop('footprints', None)
    samples = state.get('storage_samples', []) if same else []
    if samples and now < samples[-1]['at']:
        samples = []
    if not samples or now - samples[-1]['at'] >= 300:
        samples.append({'at': now, 'used': storage['used_bytes']})
    samples = [s for s in samples if 0 <= now - s['at'] <= 90000][-301:]
    baseline = next((s for s in reversed(samples) if 86400 <= now - s['at'] <= 86700), None)
    storage.update(growth_24h_bytes=storage['used_bytes'] - baseline['used'] if baseline else None,
                   growth_interval_ms=round((now - baseline['at']) * 1000) if baseline else None,
                   history_started_at=datetime.datetime.fromtimestamp(samples[0]['at'], datetime.timezone.utc).isoformat())
    state.update(storage_identity=storage['identity'], storage_samples=samples)


def footprint_sample(config, state, now, run=command):
    roots = config.get('footprint_roots', {})
    if state.get('footprint_roots') != roots:
        state.pop('footprints_at', None)
    state['footprint_roots'] = roots
    if now - state.get('footprints_at', 0) < 900 and now >= state.get('footprints_at', 0):
        return state.get('footprints', {})
    result = {}
    hot = Path(config['hot_root']).resolve()
    for label in ['factual', 'staging', 'published']:
        path = config.get('footprint_roots', {}).get(label)
        if not path:
            continue
        try:
            root = Path(path)
            if not root.is_absolute() or root.resolve() != root or not root.is_relative_to(hot) or root == hot:
                raise ValueError('INVALID_FOOTPRINT_ROOT')
            output = run(['ionice', '-c', '3', 'nice', '-n', '19', 'du', '-sx', '--block-size=1', '--', str(root)], timeout=15)
            value = int(output.split()[0])
            if value < 0:
                raise ValueError('INVALID_FOOTPRINT')
            result[label] = {'state': 'AVAILABLE', 'allocated_bytes': value, 'at': stamp()}
        except (OSError, ValueError, subprocess.SubprocessError):
            result[label] = {'state': 'UNAVAILABLE', 'at': stamp()}
    state.update(footprints_at=now, footprints=result)
    return result


def observe(config, state, now=None):
    now = time.time() if now is None else now
    result = {'schema_version': 'dashboard-host-observation-v1', 'at': stamp(),
              'authority': 'READ_ONLY_HOST_OBSERVATION', 'errors': []}
    try:
        guard = guard_sample(config['guard_journal'], now)
        sample = guard['sample']
        result['cpu'] = {'at': guard['at'], 'usage_percent': sample.get('utilization_pct', {}).get('cpu'),
                         'package_c': sample.get('cpu_c', {}).get('package'), 'package_power_w': sample.get('power_w'),
                         'thermal_active': sample.get('thermal_active', {}).get('package'),
                         'new_throttling': sample.get('new_throttling'), 'source': 'independent campaign guard'}
    except (OSError, KeyError, ValueError, TypeError):
        result['errors'].append('GUARD_OBSERVATION_UNAVAILABLE')
    try:
        result['memory'] = memory_sample()
    except (OSError, ValueError, KeyError):
        result['errors'].append('MEMORY_UNAVAILABLE')
    result['network'] = []
    for interface in sorted(Path('/sys/class/net').iterdir())[:32]:
        if interface.name == 'lo' or not (interface / 'device').exists():
            continue
        try:
            result['network'].append({'name': interface.name, 'kind': 'Wi-Fi' if (interface / 'wireless').exists() else 'Ethernet',
                                      'state': (interface / 'operstate').read_text().strip()})
        except OSError:
            pass
    supplies = []
    for supply in list(Path('/sys/class/power_supply').iterdir())[:16]:
        try:
            if (supply / 'type').read_text().strip() == 'Mains':
                supplies.append((supply / 'online').read_text().strip() == '1')
        except OSError:
            pass
    result['ac_online'] = any(supplies) if supplies else None
    result['clock'] = clock_sample()
    try:
        props = command(['systemctl', 'show', 'microstructure-heartbeat.service', '-p', 'ActiveState', '-p', 'NRestarts'])
        values = dict(line.split('=', 1) for line in props.splitlines())
        result['heartbeat_reporter'] = {'state': values.get('ActiveState', 'unknown').upper(),
                                        'restarts': int(values['NRestarts'])}
    except (OSError, ValueError, KeyError, subprocess.SubprocessError):
        result['heartbeat_reporter'] = {'state': 'UNKNOWN'}
    try:
        result['storage'] = storage_sample(config)
        result['storage']['observed_at'] = stamp()
        update_storage_history(state, result['storage'], now)
    except (OSError, ValueError, KeyError, subprocess.SubprocessError):
        result['storage'] = {'state': 'UNKNOWN', 'reason': 'OBSERVER_MOUNT_IDENTITY_UNVERIFIED'}
        state.pop('storage_identity', None)
        state.pop('storage_samples', None)
        state.pop('footprints_at', None)
        state.pop('footprints', None)
    try:
        if config.get('footprint_receipt'):
            receipt = read_json(config['footprint_receipt'])
            if receipt.get('authority') != 'READ_ONLY_DIRECTORY_ALLOCATION':
                raise ValueError('INVALID_FOOTPRINT_RECEIPT')
            result['footprints'] = receipt.get('footprints', {})
        else:
            result['footprints'] = footprint_sample(config, state, now)
    except (OSError, ValueError, KeyError, subprocess.SubprocessError):
        result['footprints'] = {}
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', required=True)
    parser.add_argument('--output-root', required=True)
    parser.add_argument('--footprints-only', action='store_true')
    parser.add_argument('--mce-state-root', type=Path)
    args = parser.parse_args()
    config = read_json(args.config, 65536)
    root = Path(args.output_root)
    root.mkdir(parents=True, exist_ok=True)
    try:
        state = read_json(root / 'state.json')
    except (OSError, ValueError):
        state = {}
    if args.footprints_only:
        observation = {'authority': 'READ_ONLY_DIRECTORY_ALLOCATION',
                       'footprints': footprint_sample(config, state, time.time())}
        target = 'footprints.json'
    else:
        observation, target = observe(config, state), 'host.json'
    atomic_json(root / 'state.json', state)
    atomic_json(root / target, observation)
    if args.mce_state_root and not args.footprints_only:
        from mce_observer import observe as observe_mce
        try:
            mce, previous = observe_mce(args.mce_state_root, state.get('mce_cpu'), run=command, now=time.time())
            state['mce_cpu'] = previous
            atomic_json(root / 'state.json', state)
        except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
            mce = {'schema_version': 'dashboard-mce-observation-v1', 'authority': 'READ_ONLY_MCE_METADATA',
                   'at': stamp(), 'state': 'UNKNOWN', 'reason': 'MCE_OBSERVATION_UNAVAILABLE'}
        atomic_json(root / 'mce.json', mce)


if __name__ == '__main__':
    main()

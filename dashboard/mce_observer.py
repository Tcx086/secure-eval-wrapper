"""Bounded MCE metadata projection. Never reads SQLite rows, raw evidence or secrets."""
import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess

DEFAULT_ROOT = Path('/var/lib/mce-alienware/mce-continuous-v1')
UNITS = ('mce-continuous-v1-owner.service', 'mce-continuous-v1-guard.service', 'mce.slice')


def read(root, name, limit=524288):
    path = root / name
    if path.resolve() != path or not path.is_relative_to(root):
        raise ValueError('LINKED_METADATA')
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, 'rb') as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
            raise ValueError('METADATA_LIMIT')
        data = stream.read(limit + 1)
        if len(data) > limit:
            raise ValueError('METADATA_LIMIT')
    value = json.loads(data)
    if not isinstance(value, dict):
        raise ValueError('INVALID_METADATA')
    return value


def number(value):
    try:
        n = int(value)
        return n if 0 <= n < 2**63 else None
    except (ValueError, TypeError):
        return None


def label(value, default='UNKNOWN'):
    return value if isinstance(value, str) and re.fullmatch(r'[A-Z][A-Z0-9_:-]{0,79}', value) else default


def text(value, limit=160):
    return value[:limit] if isinstance(value, str) else None


def source_history(root, session, previous, runtime, now):
    """Read bounded committed cycle receipts, never SQLite or staging health."""
    key = hashlib.sha256(json.dumps(session, sort_keys=True, ensure_ascii=False,
                                   separators=(',', ':'), allow_nan=False).encode()).hexdigest()
    history = {}
    limited = False

    def accept(check, at):
        if not isinstance(check, dict) or check.get('attempted') is not True:
            return
        source_id = text(check.get('source_id'), 100)
        try:
            timestamp = datetime.datetime.fromisoformat(at.replace('Z', '+00:00')).timestamp()
            if not 0 <= timestamp <= now + 5 or not source_id:
                return
        except (ValueError, TypeError, AttributeError, OverflowError):
            return
        old = history.get(source_id)
        if old and timestamp < old['timestamp']:
            return
        if len(history) >= 100 and source_id not in history:
            return
        history[source_id] = {'status': label(check.get('status')), 'added': number(check.get('added')),
                              'recorded_at': at, 'timestamp': timestamp}

    if previous and previous.get('session_key') == key:
        for source_id, item in list(previous.get('source_history', {}).items())[:100]:
            if isinstance(item, dict):
                accept(dict(item, source_id=source_id, attempted=True), item.get('recorded_at'))
    for days_back in (1, 0):
        day = (datetime.datetime.fromtimestamp(now, datetime.timezone.utc)
               - datetime.timedelta(days=days_back)).date().isoformat()
        name = f'runs/days/{day}'
        try:
            contract = read(root, name + '/contract.json')
            if not contract:
                continue
            if (contract.get('session_id') != session.get('session_id')
                    or contract.get('session_hash') != key or contract.get('utc_day') != day):
                limited = True
                continue
            path = root / name / 'receipts.jsonl'
            if path.resolve() != path:
                raise ValueError('LINKED_METADATA')
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, 'rb') as stream:
                info = os.fstat(stream.fileno())
                if not stat.S_ISREG(info.st_mode):
                    raise ValueError('INVALID_RECEIPTS')
                start = max(0, info.st_size - 524288)
                stream.seek(start)
                lines = stream.read(524288).split(b'\n')
            limited |= start > 0
            # Exclude a partial leading record and any uncommitted trailing row.
            for line in lines[1:-1] if start else lines[:-1]:
                try:
                    row = json.loads(line)
                    if not isinstance(row, dict) or row.get('session_id') != session.get('session_id'):
                        continue
                    for check in row.get('source_checks', [])[:100]:
                        accept(check, row.get('at'))
                except (ValueError, TypeError, AttributeError):
                    limited = True
        except (OSError, ValueError, KeyError, TypeError):
            limited = True
    for check in runtime.get('source_checks', [])[:100]:
        accept(check, runtime.get('at'))
    return key, history, limited


def observe(root, previous, *, run, now):
    root = Path(root)
    if root.resolve() != root or root.name != DEFAULT_ROOT.name:
        raise ValueError('FOREIGN_MCE_ROOT')
    manifest, session, config = (read(root, n) for n in ('manifest.json', 'control/session.json', 'config.json'))
    if not manifest or not session or not config:
        return {'schema_version': 'dashboard-mce-observation-v1', 'authority': 'READ_ONLY_MCE_METADATA',
                'at': datetime.datetime.fromtimestamp(now, datetime.timezone.utc).isoformat(),
                'state': 'NOT_INSTALLED', 'reason': 'MCE_METADATA_UNAVAILABLE'}, previous
    if manifest.get('state_root') != str(root) or manifest.get('instance') != root.name:
        raise ValueError('FOREIGN_MCE_MANIFEST')
    authority, stop, pause, runtime, guard = (read(root, n) for n in (
        'control/authority.json', 'control/STOP.json', 'control/PAUSE.json', 'runs/status.json', 'guard/status.json'))
    fields = ('Id', 'MainPID', 'ActiveState', 'MemoryCurrent', 'CPUUsageNSec', 'CPUQuotaPerSecUSec',
              'MemoryHigh', 'MemoryMax', 'MemorySwapMax', 'TasksMax', 'LimitNOFILE', 'CPUWeight', 'InvocationID')
    raw = run(['systemctl', 'show', *UNITS, *sum((['-p', p] for p in fields), [])])
    units = {v['Id']: v for block in raw.strip().split('\n\n')
             if (v := dict(line.split('=', 1) for line in block.splitlines() if '=' in line)) and 'Id' in v}
    owner = units.get(UNITS[0], {})
    active = owner.get('ActiveState') == 'active' and (number(owner.get('MainPID')) or 0) > 0
    cpu = number(owner.get('CPUUsageNSec'))
    cpu_percent = None
    if active and previous and previous.get('invocation') == owner.get('InvocationID'):
        delta = now - previous.get('at', now)
        if 0 < delta <= 120 and cpu is not None and previous.get('cpu_ns') is not None and cpu >= previous['cpu_ns']:
            cpu_percent = (cpu - previous['cpu_ns']) / delta / 1e7
    cpu_previous = {'invocation': owner.get('InvocationID'), 'at': now, 'cpu_ns': cpu}
    state = ('STOPPING' if stop else 'PAUSED' if pause else 'RUNNING') if active else (
        'STOPPED' if stop else 'FAILED' if owner.get('ActiveState') == 'failed' else 'AWAITING_AUTHORIZATION' if not authority else 'INACTIVE')
    runtime = runtime if runtime and runtime.get('session_id') == session.get('session_id') else {}
    checks = {x.get('source_id'): x for x in runtime.get('source_checks', []) if isinstance(x, dict)}
    session_key, history, history_limited = source_history(root, session, previous, runtime, now)
    missing = sum(s.get('enabled') is True and s.get('source_id') not in checks for s in config.get('sources', [])[:100])
    not_due = (runtime.get('status') == 'RUNNING' and missing > 0
               and number((runtime.get('outcomes') or {}).get('NOT_DUE')) == missing)
    sources = []
    for s in config.get('sources', [])[:100]:
        source_id = text(s.get('source_id'), 100)
        if not source_id:
            continue
        check = checks.get(source_id)
        last = history.get(source_id, {})
        sources.append({'source_id': source_id, 'name': text(s.get('canonical_name')),
            'enabled': s.get('enabled') is True, 'category': text(s.get('category'), 80),
            'interval_seconds': number(s.get('refresh_seconds')),
            'last_cycle_status': 'DISABLED' if not s.get('enabled') else label(check.get('status')) if check else
                'NOT_STARTED' if not runtime else 'PAUSED' if runtime.get('status') == 'PAUSED' else
                'STOPPED' if runtime.get('status') == 'STOPPED_WITH_EVIDENCE' else
                'NOT_DUE' if not_due else 'NOT_CHECKED',
            'last_cycle_added': number(check.get('added')) if check else None,
            'last_attempt_status': last.get('status', 'NO_RECORDED_ATTEMPT'),
            'last_attempt_recorded_at': last.get('recorded_at'), 'last_attempt_added': last.get('added')})
    allowed = {s['source_id'] for s in sources}
    previous = dict(cpu_previous, session_key=session_key,
                    source_history={k: v for k, v in history.items() if k in allowed})
    result = {'schema_version': 'dashboard-mce-observation-v1', 'authority': 'READ_ONLY_MCE_METADATA',
        'at': datetime.datetime.fromtimestamp(now, datetime.timezone.utc).isoformat(), 'state': state,
        'session_id': text(session.get('session_id'), 80), 'release': text(session.get('release_hash'), 40),
        'authorized': authority is not None, 'stop_latched': stop is not None, 'paused': pause is not None,
        'runtime_at': text(runtime.get('at')), 'last_cycle_added': number(runtime.get('observations_added')),
        'last_cycle_outcomes': {label(k): number(v) for k, v in runtime.get('outcomes', {}).items()},
        'publication': {k: text((runtime.get('publication') or {}).get(k)) for k in ('status', 'snapshot_id', 'built_at')},
        'guard': label((guard or {}).get('status'), 'NOT_STARTED'), 'sources': sources,
        'source_history_scope': 'CURRENT_SESSION_BOUNDED_RECEIPTS_AND_OBSERVER_CACHE',
        'source_history_limited': history_limited,
        'source_total': len(sources), 'source_enabled': sum(s['enabled'] for s in sources),
        'resources': {'cpu_percent': cpu_percent, 'memory_current': number(owner.get('MemoryCurrent')) if active else None,
                      'aggregate': {k: text(units.get('mce.slice', {}).get(k), 40) for k in ('CPUQuotaPerSecUSec', 'MemoryMax', 'MemorySwapMax')},
                      'limits': {k: text(owner.get(k), 40) for k in fields if k not in ('Id', 'InvocationID', 'MainPID', 'ActiveState', 'MemoryCurrent', 'CPUUsageNSec')}},
        'storage': {'state': 'UNKNOWN'}}
    try:
        mount = json.loads(run(['findmnt', '--json', '--mountpoint', str(root.parent), '-o', 'TARGET,UUID,FSTYPE,OPTIONS']))['filesystems'][0]
        if mount['target'] != str(root.parent) or mount['uuid'] != manifest['storage_uuid'] or mount['fstype'] != 'ext4':
            raise ValueError('MCE_MOUNT_IDENTITY_UNVERIFIED')
        v = os.statvfs(root);total = v.f_blocks * v.f_frsize;used = (v.f_blocks - v.f_bfree) * v.f_frsize
        percent = used * 100 / total
        layout = read(root, 'data/layout.json') or {};epoch = number(layout.get('active_epoch'))
        if epoch is None or epoch > 1000000:
            raise ValueError('INVALID_PARTITION')
        main = root / f'data/partitions/{epoch:06d}/context.sqlite'
        active_bytes = 0
        for base in (main, root / 'data/global.sqlite'):
            for suffix in ('', '-wal', '-shm', '-journal'):
                p = Path(str(base) + suffix)
                if p.exists():
                    if p.resolve() != p or not p.is_file():
                        raise ValueError('LINKED_SQLITE_METADATA')
                    active_bytes += p.stat().st_size
        result['storage'] = {'state': 'STOP' if percent >= 90 else 'PAUSE' if percent >= 80 else 'WARN' if percent >= 70 else 'OK',
            'allocated_bytes': number(manifest.get('allocated_bytes')), 'total_bytes': total, 'used_bytes': used,
            'available_bytes': v.f_bavail * v.f_frsize, 'utilization_percent': percent,
            'active_sqlite_bytes': active_bytes, 'main_bytes': main.stat().st_size,
            'rollover_bytes': 384 * 1024**2, 'main_limit_bytes': 512 * 1024**2,
            'active_limit_bytes': 1024**3, 'warning_percent': 70, 'pause_percent': 80, 'stop_percent': 90}
    except (OSError, ValueError, KeyError, TypeError, IndexError, subprocess.SubprocessError):
        result['storage'] = {'state': 'UNKNOWN', 'reason': 'MCE_STORAGE_UNVERIFIED'}
    return result, previous

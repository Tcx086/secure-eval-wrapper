#!/usr/bin/python3
"""Explicit operator lease for a continuous campaign, bounded to eight days.
No background renewal, process control, clock changes or package operations.
"""
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import subprocess
import tempfile
import time

PATH = Path('/etc/acquisition-maintenance/continuous-window.json')
MAX_WINDOW = 8 * 86400
DRAIN = 300
UNITS = ('microstructure-campaign.service', 'microstructure-collector.service')


def trusted(path):
    for item in (path, *path.parents):
        info = item.lstat()
        if item.is_symlink() or info.st_uid != 0 or info.st_mode & 0o022:
            raise ValueError('Untrusted continuous-window path: ' + str(item))


def validate(value, boot, monotonic):
    if not value:
        return None
    if not isinstance(value,dict):
        raise ValueError('Invalid continuous-window object')
    fields = ('issued_monotonic', 'stop_monotonic', 'expires_monotonic', 'issued_unix', 'expires_unix')
    if any(type(value.get(k)) not in (int, float) or not math.isfinite(value[k]) for k in fields):
        raise ValueError('Invalid continuous-window times')
    if (value.get('version') != 1 or tuple(value.get('units', [])) != UNITS
            or not value.get('campaign_id') or not value.get('config_sha256')
            or not isinstance(value.get('reason'),str) or not value['reason'].strip()
            or not 0 < value['expires_monotonic'] - value['issued_monotonic'] <= MAX_WINDOW
            or not 0 < value['expires_unix'] - value['issued_unix'] <= MAX_WINDOW
            or value['expires_monotonic'] - value['stop_monotonic'] != DRAIN):
        raise ValueError('Invalid bounded continuous window')
    if value['boot_id'] != boot or monotonic < value['issued_monotonic']:
        return None
    return value


def read_window(path=None, boot=None, monotonic=None):
    path = PATH if path is None else path
    if not path.exists():
        return None
    trusted(path)
    value = json.loads(path.read_text())
    return validate(value, boot or Path('/proc/sys/kernel/random/boot_id').read_text().strip(),
                    time.monotonic() if monotonic is None else monotonic)


def save(path, value):
    descriptor, name = tempfile.mkstemp(prefix='.continuous-', dir=path.parent)
    try:
        with os.fdopen(descriptor, 'w') as stream:
            os.fchmod(stream.fileno(), 0o644)
            json.dump(value, stream, allow_nan=False); stream.flush(); os.fsync(stream.fileno())
        os.replace(name, path)
        directory = os.open(path.parent, os.O_DIRECTORY)
        try: os.fsync(directory)
        finally: os.close(directory)
    finally:
        if os.path.exists(name): os.unlink(name)


def issue(config_path, hours, reason, *, renew=False, path=None, clock=time, inspect=None):
    if os.geteuid() != 0:
        raise ValueError('Root required for explicit maintenance confirmation')
    path = PATH if path is None else path
    config_path = Path(config_path)
    trusted(config_path)
    config = json.loads(config_path.read_text())
    if config['profile']['mode'] != 'continuous' or not reason.strip() or len(reason) > 500:
        raise ValueError('Require continuous profile and a bounded operator reason')
    if type(hours) is not int or not 1 <= hours <= 192:
        raise ValueError('Maintenance confirmation must be 1..192 hours including drain')
    finalization=config['profile'].get('finalization_seconds',0)
    if type(finalization) is not int or not 0 <= finalization <= 7200 or hours*3600 <= DRAIN+finalization+180:
        raise ValueError('Confirmation must cover native finalization, drain and capture; use at least 2 hours for the default profile')
    trusted(path.parent)
    lock = path.with_suffix('.lock')
    if lock.exists(): trusted(lock)
    with lock.open('a') as handle:
        os.chmod(lock, 0o600); fcntl.flock(handle, fcntl.LOCK_EX)
        boot = Path('/proc/sys/kernel/random/boot_id').read_text().strip()
        mono, wall = clock.monotonic(), clock.time()
        old = read_window(path, boot, mono)
        digest = hashlib.sha256(config_path.read_bytes()).hexdigest()
        invocation = None
        if renew:
            if (not old or mono >= old['stop_monotonic'] or old['campaign_id'] != config['campaign_id']
                    or old['config_sha256'] != digest):
                raise ValueError('Expired, foreign or changed campaign cannot be renewed')
            if inspect is None:
                text = subprocess.check_output(['systemctl', 'show', UNITS[0], '-p', 'InvocationID', '-p', 'ActiveState'], text=True, timeout=5)
                current = dict(line.split('=', 1) for line in text.splitlines())
            else: current = inspect()
            invocation = current['InvocationID']
            if current['ActiveState'] != 'active' or not invocation or invocation != old.get('invocation_id'):
                raise ValueError('Continuous campaign invocation changed or stopped')
            if (Path(config['state_root']) / 'SAFETY-STOP.json').exists():
                raise ValueError('Stopped campaign cannot be renewed')
        elif path.exists():
            raise ValueError('Prior lease retained; archive it explicitly before a new campaign')
        if renew and mono+hours*3600 <= old['expires_monotonic']:
            raise ValueError('Renewal must extend the current protection deadline')
        value = dict(version=1, units=list(UNITS), campaign_id=config['campaign_id'], config_sha256=digest,
                     boot_id=boot, issued_monotonic=mono, stop_monotonic=mono + hours*3600-DRAIN,
                     expires_monotonic=mono+hours*3600, issued_unix=wall, expires_unix=wall+hours*3600,
                     reason=reason, invocation_id=invocation, generation=(old or {}).get('generation', 0)+1)
        # Append-only confirmations precede activation of the new deadline.
        audit = path.with_suffix('.confirmations.jsonl')
        if audit.exists(): trusted(audit)
        with audit.open('a') as stream:
            os.chmod(audit, 0o600); stream.write(json.dumps(value)+'\n');stream.flush();os.fsync(stream.fileno())
        save(path, value)
        return value


def bind(config, invocation, path=None):
    if os.geteuid() != 0 or not invocation:
        raise ValueError('Root and exact controller invocation required')
    path = PATH if path is None else path
    with path.with_suffix('.lock').open('a') as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        value = read_window(path)
        if (not value or time.monotonic() >= value['stop_monotonic'] or value['campaign_id'] != config['campaign_id']
                or value['config_sha256'] != hashlib.sha256(Path(config['config_path']).read_bytes()).hexdigest()
                or value.get('invocation_id') not in (None, invocation)):
            raise ValueError('No matching live operator confirmation')
        value['invocation_id'] = invocation
        save(path, value)
        return value

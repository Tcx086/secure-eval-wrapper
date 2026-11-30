#!/usr/bin/env python3
"""Advisory heartbeat adapter for the existing pinned continuous MCE release.

Sensor failures remain explicit; control, storage and evidence-write errors fail.
This entrypoint cannot start, authorize or resume acquisition.
"""
import argparse
import importlib
import json
import os
from pathlib import Path
import stat
import sys


def read_thermal(root=Path('/sys/class/hwmon')):
    values, errors = {}, {}
    for path in sorted(root.glob('hwmon*/temp*_input')):
        try:
            values[str(path)] = path.read_text().strip()
        except OSError as error:
            errors[str(path)] = {'error_type': type(error).__name__, 'errno': error.errno}
    status = 'PARTIAL' if values and errors else 'COMPLETE' if values else 'UNAVAILABLE'
    return values, errors, status


def emit(native):
    native.require(os.geteuid() == 0, 'Root operational observer required')
    native.manifest()
    control = native.Control(native.BASE / 'control')
    thermal, errors, status = read_thermal()
    pressure = {name: Path('/proc/pressure', name).read_text()
                if Path('/proc/pressure', name).exists() else None for name in ('cpu', 'memory', 'io')}
    result = dict(at=native.stamp(), boot_id=control.boot, session_id=control.spec()['session_id'],
                  owner=native.properties(native.OWNER), guard=native.properties(native.GUARD),
                  thermal=thermal, thermal_errors=errors, thermal_status=status, pressure=pressure,
                  runtime=native.read(native.BASE / 'runs/status.json')
                  if (native.BASE / 'runs/status.json').exists() else None)
    native.save(native.BASE / 'guard/heartbeat.json', result)
    with (native.BASE / 'guard' / ('heartbeat-' + result['at'][:10] + '.jsonl')).open('ab') as stream:
        stream.write(json.dumps(result).encode() + b'\n')
        stream.flush()
        os.fsync(stream.fileno())
    print(json.dumps({'at': result['at'], 'status': 'RECORDED', 'thermal_status': status,
                      'readable_sensors': len(thermal), 'sensor_errors': errors}))
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--release', type=Path, required=True)
    args = parser.parse_args()
    release = args.release
    if not release.is_absolute() or release.parent != Path('/opt/mce-intelligence/releases'):
        raise ValueError('Exact installed MCE release required')
    entry = release / 'deploy/alienware/continuous_entry.py'
    for path in (entry, *entry.parents):
        info = path.lstat()
        if path.is_symlink() or info.st_uid != 0 or info.st_mode & 0o022:
            raise ValueError('Untrusted MCE release')
    if not stat.S_ISREG(entry.stat().st_mode):
        raise ValueError('Missing native MCE entrypoint')
    sys.path.insert(0, str(entry.parent))
    emit(importlib.import_module('continuous_entry'))


if __name__ == '__main__':
    main()

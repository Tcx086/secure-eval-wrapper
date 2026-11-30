#!/usr/bin/python3
"""Explicit root-only maintenance setup/rollback. Never starts acquisition or APT."""
from contextlib import ExitStack
import argparse
import base64
import fcntl
import hashlib
import importlib.machinery
import importlib.util
import json
import os
from pathlib import Path
import stat
import subprocess
import time

HERE = Path(__file__).resolve().parent
loader = importlib.machinery.SourceFileLoader('policy', str(HERE / 'acquisition-maintenance-policy'))
spec = importlib.util.spec_from_loader(loader.name, loader)
policy = importlib.util.module_from_spec(spec)
loader.exec_module(policy)
FILES = {
    policy.HELPER: 'acquisition-maintenance-policy',
    str(policy.CONFIG): None,
    '/usr/local/libexec/continuous_lease.py': 'continuous_lease.py',
    '/usr/local/libexec/mce_continuous_lease.py': 'mce_continuous_lease.py',
    '/etc/apt/apt.conf.d/90-acquisition-maintenance': '90-acquisition-maintenance.apt.conf',
    '/etc/needrestart/conf.d/90-acquisition-maintenance.conf': '90-acquisition-maintenance.conf',
    '/etc/systemd/system/apt-daily.service.d/90-acquisition-maintenance.conf': '90-acquisition-maintenance.systemd.conf',
    '/etc/systemd/system/apt-daily-upgrade.service.d/90-acquisition-maintenance.conf': '90-acquisition-maintenance.systemd.conf',
}


def sha(data):
    return hashlib.sha256(data).hexdigest()


def snapshot(path):
    if not path.exists() and not path.is_symlink():
        return None
    policy.trusted(path)
    meta = path.stat()
    return dict(data=base64.b64encode(path.read_bytes()).decode(), mode=stat.S_IMODE(meta.st_mode),
                uid=meta.st_uid, gid=meta.st_gid)


def atomic(path, data, mode, owner=(0, 0)):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o755)
    temp = path.with_name(path.name + '.installing')
    # A crash can leave a temp file. Refuse it; rollback/review precedes retry.
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    with os.fdopen(fd, 'wb') as stream:
        stream.write(data); stream.flush()
        os.fchmod(stream.fileno(), mode)
        os.fchown(stream.fileno(), *owner)
        os.fsync(stream.fileno())
    os.replace(temp, path)
    fd = os.open(path.parent, os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def install(backup, fallback_seconds, extra_units):
    if not 1 <= fallback_seconds <= policy.MAX_WINDOW:
        raise ValueError('Specify fixed fallback of 1..691200 seconds; never renew during acquisition')
    if backup.exists():
        raise ValueError('Backup already exists; review/rollback interrupted setup before retry')
    existing = policy.secure_read(policy.CONFIG) if policy.CONFIG.exists() else None
    if existing:
        policy.validate_config(existing)
    units = list(dict.fromkeys(policy.REQUIRED_UNITS + (existing['acquisition_units'] if existing else []) + extra_units))
    if any(u['ActiveState'] in policy.ACTIVE for u in policy.query_units(units)):
        raise ValueError('Acquisition active; synchronize only after all Factory/MCE windows end')
    now = time.time()
    config = dict(version=1, installed_at_unix=now, query_failure_defer_until_unix=now + fallback_seconds,
                  acquisition_units=units)
    policy.validate_config(config)
    rows = []
    for name, source in FILES.items():
        data = (HERE / source).read_bytes() if source else (json.dumps(config, indent=2) + '\n').encode()
        rows.append(dict(path=name, original=snapshot(Path(name)), installed_sha256=sha(data),
                         installed_base64=base64.b64encode(data).decode(), mode=0o755 if name == policy.HELPER else 0o644))
    # The manifest is durable before the first target changes, including partial setup.
    atomic(backup, (json.dumps(dict(version=1, files=rows), indent=2) + '\n').encode(), 0o600)
    for row in rows:
        atomic(Path(row['path']), base64.b64decode(row['installed_base64']), row['mode'])


def rollback(backup):
    policy.trusted(backup)
    manifest = json.loads(backup.read_text())
    rows = manifest['files']
    if manifest['version'] != 1 or {r['path'] for r in rows} != set(FILES) or len(rows) != len(FILES):
        raise ValueError('Invalid rollback inventory')
    # Check every file before restoring any file; do not overwrite later edits.
    for row in rows:
        path = Path(row['path'])
        before = row['original']
        accepted = {row['installed_sha256']}
        if before:
            accepted.add(sha(base64.b64decode(before['data'])))
        for candidate in (path, path.with_name(path.name + '.installing')):
            if candidate.exists() or candidate.is_symlink():
                policy.trusted(candidate)
                data = candidate.read_bytes()
                partial = candidate != path and base64.b64decode(row['installed_base64']).startswith(data)
                if sha(data) not in accepted and not partial:
                    raise ValueError('File changed after setup; manual review required: ' + str(candidate))
    # Remove/restore hooks first, then config/helper. Never leave dangling hooks.
    for row in list(reversed(rows[2:])) + [rows[1], rows[0]]:
        path = Path(row['path'])
        path.with_name(path.name + '.installing').unlink(missing_ok=True)
        if row['original']:
            atomic(path, base64.b64decode(row['original']['data']), row['original']['mode'],
                   (row['original']['uid'], row['original']['gid']))
        else:
            path.unlink(missing_ok=True)
    policy.OVERRIDE.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('operation', choices=('install', 'rollback'))
    parser.add_argument('--backup', type=Path, required=True, help='new absolute root-only manifest, outside the release checkout')
    parser.add_argument('--fallback-seconds', type=int, default=0)
    parser.add_argument('--unit', action='append', default=[], help='additional exact unit or bounded acquisition pattern')
    args = parser.parse_args()
    if os.geteuid() != 0 or not args.backup.is_absolute():
        raise ValueError('Root and absolute backup path required')
    policy.maintenance_idle()
    with ExitStack() as stack:
        for name in ('/var/lib/dpkg/lock-frontend', '/var/lib/dpkg/lock'):
            stream = stack.enter_context(open(name, 'r+'))
            fcntl.lockf(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if args.operation == 'install':
            install(args.backup, args.fallback_seconds, args.unit)
        else:
            policy.trusted(args.backup)
            saved = json.loads(args.backup.read_text())
            config_row = next(r for r in saved['files'] if r['path'] == str(policy.CONFIG))
            units = json.loads(base64.b64decode(config_row['installed_base64']))['acquisition_units']
            if policy.CONFIG.exists():
                units += policy.secure_read(policy.CONFIG)['acquisition_units']
            if any(u['ActiveState'] in policy.ACTIVE for u in policy.query_units(list(dict.fromkeys(units + args.unit)))):
                raise ValueError('Acquisition active; rollback requires all affected windows to end')
            rollback(args.backup)
        subprocess.run(['/usr/bin/systemctl', 'daemon-reload'], check=True, timeout=20)
    print(json.dumps(dict(result='COMPLETE', operation=args.operation, backup=str(args.backup))))


if __name__ == '__main__':
    try:
        main()
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
        raise SystemExit('Maintenance setup failed: ' + str(error))

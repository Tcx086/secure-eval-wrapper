#!/usr/bin/python3
"""Finite supplementary funding owner. Installation never authorizes acquisition."""
import argparse
import fcntl
import grp
import hashlib
import json
import os
from pathlib import Path
import pwd
import subprocess
import sys

REPO = Path(__file__).resolve().parents[3]
UNIT = 'microstructure-funding.service'
CONFIG = Path('/etc/microstructure/funding.json')
AUTHORIZATION = Path('/etc/microstructure/funding-authorized.json')
sys.dont_write_bytecode = True


def trusted(path):
    for item in (path, *path.parents):
        info = item.lstat()
        if item.is_symlink() or info.st_uid != 0 or info.st_mode & 0o022:
            raise ValueError('untrusted funding input: ' + str(item))


def command(*args):
    return subprocess.check_output(args, text=True, timeout=30).strip()


def validate(config, mount, *, uid=None, gid=None):
    user = pwd.getpwnam('microstructure')
    readers = grp.getgrnam('microstructure-readers')
    uid = os.geteuid() if uid is None else uid
    gid = os.getegid() if gid is None else gid
    if uid != user.pw_uid or uid == 0 or gid != user.pw_gid or gid == readers.gr_gid:
        raise ValueError('dedicated non-root funding owner required')
    if config.get('version') != 1 or config.get('duration_seconds') != 1800:
        raise ValueError('only the reviewed finite 1800-second profile is supported')
    root = Path(config['root'])
    hot = Path('/srv/microstructure/hot')
    if root != hot / 'supplementary-funding-v1/published' or root.is_symlink() or root.resolve() != root:
        raise ValueError('dedicated Lexar funding root required')
    if (mount.get('target') != str(hot) or mount.get('uuid') != config['hot_uuid'] or
            mount.get('fstype') != 'ext4' or 'rw' not in mount.get('options', '').split(',')):
        raise ValueError('funding storage identity is not admitted')
    info = root.stat()
    if info.st_uid != user.pw_uid or info.st_gid != readers.gr_gid or info.st_mode & 0o027:
        raise ValueError('funding root must deny research/group writes and other access')
    if config.get('minimum_free_bytes') != 53687091200:
        raise ValueError('reviewed 50 GiB storage floor required')
    stats = os.statvfs(root)
    if stats.f_bavail * stats.f_frsize < config['minimum_free_bytes']:
        raise ValueError('insufficient funding storage headroom')
    if config.get('historical_enabled') is not False or config.get('liquidation_enabled') is not False:
        raise ValueError('historical and liquidation acquisition must remain disabled')
    return root


def validate_authorization(authorization, config_hash, boot_id, now):
    if (authorization.get('config_sha256') != config_hash or authorization.get('boot_id') != boot_id or
            not now < authorization.get('expires_unix', 0) <= now + 3600):
        raise ValueError('fresh explicit bounded funding authorization required')


def preflight(*, active=False):
    trusted(CONFIG)
    config = json.loads(CONFIG.read_text())
    trusted(REPO)
    sha = command('git', '-c', f'safe.directory={REPO}', '-C', str(REPO), 'rev-parse', 'HEAD')
    if config['source_sha'] != sha or command('git', '-c', f'safe.directory={REPO}', '-C', str(REPO), 'status', '--porcelain'):
        raise ValueError('exact clean funding release required')
    sys.path.insert(0, str(REPO / 'runtime/scripts'))
    from collector_build import verify
    verify(REPO, sha)
    mount = json.loads(command('findmnt', '--json', '-T', config['root'], '-o', 'TARGET,UUID,FSTYPE,OPTIONS'))['filesystems'][0]
    root = validate(config, mount)
    # Use a separate config with the existing native storage guard; never bypass it.
    os.environ['COLLECTOR_CONFIG'] = str(CONFIG)
    sys.path.insert(0, str(REPO))
    from backtest.discovery.data.linux_storage import health
    storage = health(config, [root])
    from linux_collector import clock_status, maintenance_admission
    clock = clock_status(command('chronyc', '-n', 'tracking'))
    admission = maintenance_admission(dict(duration_ms=1800000, shutdown_seconds=180, service_unit=UNIT), active=active)
    if active:
        identity = dict(line.split('=', 1) for line in command('systemctl', 'show', UNIT, '-p', 'MainPID', '-p', 'InvocationID').splitlines())
        group = Path('/proc/self/cgroup').read_text().strip()
        if (identity.get('MainPID') != str(os.getpid()) or
                identity.get('InvocationID') != os.environ.get('INVOCATION_ID') or
                group != '0::/system.slice/' + UNIT):
            raise ValueError('funding must be the systemd main process in its exact cgroup')
        trusted(AUTHORIZATION)
        authorization = json.loads(AUTHORIZATION.read_text())
        import time
        validate_authorization(authorization, hashlib.sha256(CONFIG.read_bytes()).hexdigest(),
                               Path('/proc/sys/kernel/random/boot_id').read_text().strip(), time.time())
    return config, dict(result='PASS', source_sha=sha, root=str(root), clock=clock,
                        storage=storage, maintenance=admission, authorized=active, production_coverage_certified=False)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('operation', choices=['preflight', 'run'])
    args = parser.parse_args()
    active = args.operation == 'run'
    config, report = preflight(active=active)
    if not active:
        print(json.dumps(report))
        return
    # Inherited flock supplements the CLI's exclusive owner file, including stale recovery.
    fd = os.open(str(Path(config['root']) / '.service-owner.lock'), os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o640)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    # Each exact root-created authorization is single-use, even after a crash.
    token = hashlib.sha256(AUTHORIZATION.read_bytes()).hexdigest()
    consumed = os.open(str(Path(config['root']) / ('.authorization-used-' + token)),
                       os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o640)
    os.fsync(consumed)
    os.close(consumed)
    parent = os.open(config['root'], os.O_DIRECTORY)
    os.fsync(parent)
    os.close(parent)
    os.set_inheritable(fd, True)
    os.execv('/opt/node/bin/node', ['/opt/node/bin/node', str(REPO / 'runtime/dist/src/funding-cli.js'),
                                     config['root'], str(Path('/opt/microstructure-venvs') / config['source_sha'] / 'bin/python'),
                                     '1800', '--enable'])


if __name__ == '__main__':
    main()

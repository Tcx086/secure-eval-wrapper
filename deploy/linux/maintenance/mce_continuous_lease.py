"""Read-only MCE lease consumer for the existing shared maintenance policy.

Never issues/renews authority, starts processes, changes clocks or performs APT work.
"""
import hashlib
import json
import math
from pathlib import Path
import socket
import stat
import time

COMMIT = 'e5fd4811978d54c5548a7cbdc6069f31c65caef0'
CONFIG_HASH = 'cd41672fe47e2bdec6d03ea2e0c89ea7f4d97a53732f460e459f79132b483573'
BASE = Path('/var/lib/mce-alienware/mce-continuous-v1')
RELEASE = Path('/opt/mce-intelligence/releases/mce-continuous-v1-e5fd4811978d')
OWNER = 'mce-continuous-v1-owner.service'
GUARD = 'mce-continuous-v1-guard.service'
OBSERVER = 'mce-continuous-v1-storage.service'
UNITS = (OWNER, GUARD, OBSERVER)
ACTIVE = {'active', 'activating', 'deactivating', 'reloading'}
MAX_LEASE = 8 * 86400
MAX_REVIEW = 28 * 86400
DRAIN = 300
STOP_DRAIN = 150
STARTUP = 45


def require(condition, reason):
    if not condition:
        raise ValueError('MCE maintenance: ' + reason)


def lease_digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':'),
                                     ensure_ascii=False, allow_nan=False).encode()).hexdigest()


def secure_json(path):
    path = Path(path)
    for p in (path, *path.parents):
        meta = p.lstat()
        require(not p.is_symlink() and meta.st_uid == 0 and not meta.st_mode & 0o022,
                'untrusted path ' + str(p))
    require(stat.S_ISREG(path.stat().st_mode) and path.stat().st_size <= 1024 * 1024,
            'invalid trusted file')
    return json.loads(path.read_bytes())


def check_identity(manifest, session, config, release, machine_hash, hostname):
    require(manifest.get('instance') == 'mce-continuous-v1' and
            manifest.get('state_root') == str(BASE) and manifest.get('release') == str(RELEASE),
            'foreign namespace')
    require(hostname == manifest.get('host') == 'alienware-collector' and
            manifest.get('machine_id_sha256') == machine_hash, 'host identity changed')
    require(manifest.get('candidate_commit') == release.get('source_commit') == COMMIT,
            'source commit changed')
    require(manifest.get('code_hashes') == release.get('files') and
            isinstance(release.get('files'), dict) and bool(release['files']), 'release inventory changed')
    require(manifest.get('config_hash') == lease_digest(config) == CONFIG_HASH, 'source configuration changed')
    require(session.get('contract') == 'MCE_CONTINUOUS_SESSION_V1' and
            session.get('mode') == 'continuous' and session.get('duration_seconds') is None and
            session.get('config_hash') == CONFIG_HASH and session.get('release_hash') == COMMIT and
            isinstance(session.get('session_id'), str) and bool(session['session_id']), 'session identity changed')
    return True


def read_state():
    manifest = secure_json(BASE / 'manifest.json')
    session = secure_json(BASE / 'control/session.json')
    config = secure_json(BASE / 'config.json')
    release = secure_json(RELEASE / 'release.json')
    check_identity(manifest, session, config, release,
                   hashlib.sha256(Path('/etc/machine-id').read_bytes()).hexdigest(), socket.gethostname())
    # The runtime independently hashes the complete release before admission. Check
    # the control/authority implementation itself here without hashing data files.
    for name in ('deploy/alienware/continuous_entry.py', 'tools/intelligence/run_continuous.py'):
        p = RELEASE / name
        for ancestor in (p, *p.parents):
            s = ancestor.lstat()
            require(not ancestor.is_symlink() and s.st_uid == 0 and not s.st_mode & 0o022,
                    'untrusted release control')
        require(hashlib.sha256(p.read_bytes()).hexdigest() == release['files'][name], 'control source changed')
    return dict(manifest=manifest, session=session,
                authority=secure_json(BASE / 'control/authority.json')
                if (BASE / 'control/authority.json').exists() else None,
                stop=secure_json(BASE / 'control/STOP.json') if (BASE / 'control/STOP.json').exists() else None)


def validate_authority(state, boot, mono, wall):
    a = state.get('authority')
    require(isinstance(a, dict), 'missing finite authority')
    require(a.get('contract') == 'MCE_MAINTENANCE_LEASE_V1' and
            a.get('session_hash') == lease_digest(state['session']) and
            type(a.get('generation')) is int and a['generation'] > 0, 'foreign authority')
    fields = ('issued_monotonic', 'issued_unix', 'expires_monotonic', 'expires_unix',
              'review_until_monotonic', 'review_until_unix', 'review_issued_monotonic', 'review_issued_unix')
    require(all(type(a.get(k)) in (int, float) and math.isfinite(a[k]) for k in fields), 'nonfinite authority')
    require(0 < a['expires_monotonic'] - a['issued_monotonic'] <= MAX_LEASE and
            0 < a['expires_unix'] - a['issued_unix'] <= MAX_LEASE and
            0 < a['review_until_monotonic'] - a['review_issued_monotonic'] <= MAX_REVIEW and
            0 < a['review_until_unix'] - a['review_issued_unix'] <= MAX_REVIEW, 'unbounded lease/review')
    # A known expired/rebooted authority must release, not obtain another fallback window.
    if a.get('boot_id') != boot or mono < a['issued_monotonic']:
        return 0
    require(a['review_issued_monotonic'] <= mono and a['review_issued_unix'] <= wall,
            'security review cannot be future-dated')
    require(abs((wall-a['issued_unix'])-(mono-a['issued_monotonic'])) <= 5, 'clock discontinuity')
    end = min(a['expires_monotonic'], a['review_until_monotonic'],
              mono+a['expires_unix']-wall, mono+a['review_until_unix']-wall)
    stop = state.get('stop')
    if stop:
        require(isinstance(stop, dict) and stop.get('boot_id') == boot and
                type(stop.get('monotonic')) in (int, float) and math.isfinite(stop['monotonic']) and
                0 <= stop['monotonic'] <= mono and stop.get('authority_generation') == a['generation'],
                'invalid stop evidence')
        end = min(end, stop['monotonic'] + STOP_DRAIN)
    return end


def activation(unit):
    key = ('InactiveExitTimestampMonotonic' if unit.get('ActiveState') == 'activating'
           else 'ActiveEnterTimestampMonotonic')
    start = int(unit.get(key, '0')) / 1e6
    if not start:
        start = int(unit.get('InactiveExitTimestampMonotonic', '0')) / 1e6
    return start


def deadlines(units, boot, mono, wall, state=None):
    live = {u['Id']: u for u in units if u['Id'] in UNITS and u['ActiveState'] in ACTIVE}
    if not live:
        return {}
    state = read_state() if state is None else state
    end = validate_authority(state, boot, mono, wall)
    if end <= mono:
        return {name: end for name in live}
    authority = state['authority']
    stopped = bool(state.get('stop'))
    guard = live.get(GUARD)
    owner = live.get(OWNER)
    for name, key in ((GUARD, 'guard_invocation'), (OWNER, 'owner_invocation')):
        unit = live.get(name)
        if unit is None:
            continue
        start = activation(unit)
        require(0 < start <= mono and unit.get('Restart') == 'no' and
                bool(unit.get('InvocationID')), 'invalid native unit identity')
        require(int(unit.get('MainPID', '0')) > 0 or unit.get('ActiveState') == 'deactivating',
                'missing native process')
        invocation = authority.get(key)
        if invocation is None:
            require(mono-start < STARTUP and
                    mono-authority['issued_monotonic'] < 2*STARTUP, 'unbound startup expired')
        else:
            require(invocation == unit['InvocationID'], 'spent/foreign native invocation')
    if not stopped and (owner or guard):
        require(guard is not None, 'owner without independent Guard')
        if owner is None:
            require(mono-activation(guard) < STARTUP, 'owner startup deadline expired')
    result = {}
    for name, unit in live.items():
        if name == OBSERVER:
            require(unit.get('Type') == 'oneshot' and unit.get('TimeoutStartUSec') == '30s' and
                    unit.get('Restart') == 'no', 'observer is not bounded')
            start = activation(unit)
            require(0 < start <= mono, 'invalid observer activation')
            result[name] = min(end, start+30)
        else:
            # With STOP present, only the original finite <=150s drain remains.
            result[name] = end
    return result


def admission(units, unit, require_active=False, *, boot=None, mono=None, wall=None, state=None):
    require(unit in UNITS, 'foreign service target')
    mono = time.monotonic() if mono is None else mono
    wall = time.time() if wall is None else wall
    boot = Path('/proc/sys/kernel/random/boot_id').read_text().strip() if boot is None else boot
    state = read_state() if state is None else state
    own = next((u for u in units if u['Id'] == unit), None)
    require(own is not None and own.get('Restart') == 'no', 'missing/restarting unit')
    any_live = any(u['Id'] in UNITS and u['ActiveState'] in ACTIVE for u in units)
    if not any_live:
        require(not require_active, 'inactive readiness is not active authority')
        # Readiness creates no hold and does not issue an initial or renewed lease.
        return MAX_LEASE
    end = validate_authority(state, boot, mono, wall)
    require(not state.get('stop') and end-DRAIN > mono, 'stopped/expired acquisition authority')
    bounds = deadlines(units, boot, mono, wall, state)
    if require_active:
        require(unit in bounds and bounds[unit] > mono, 'no active native window')
    return min(MAX_LEASE, end-DRAIN-mono)

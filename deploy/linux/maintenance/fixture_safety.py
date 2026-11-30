"""Fail-closed start boundary for explicitly registered disposable systemd fixtures.

No production service starts, masks, stops or configuration mutations are performed.
Dependencies are inspected from the manager's loaded configuration before each start.
"""
import hashlib
import json
from pathlib import Path
import re
import subprocess

EDGES = ('Requires', 'Wants', 'Requisite', 'BindsTo', 'Upholds', 'OnFailure', 'OnSuccess', 'Triggers')
STOP_EDGES = ('PropagatesStopTo', 'ConsistsOf', 'BoundBy', 'RequiredBy')
ACTION_FIELDS = ('FailureAction', 'SuccessAction', 'StartLimitAction', 'JobTimeoutAction')
EXEC_FIELDS = ('ExecCondition', 'ExecStartPre', 'ExecStart', 'ExecStartPost', 'ExecStop', 'ExecStopPost', 'ExecReload')
STATE_FIELDS = ('ActiveState', 'SubState', 'MainPID', 'InvocationID', 'NRestarts', 'ExecMainStartTimestampMonotonic', 'ExecMainExitTimestampMonotonic')

class UnsafeFixture(RuntimeError):
    pass

def query(unit, fields):
    result = subprocess.run(['systemctl', 'show', '--all', *['--property=' + field for field in fields], '--', unit], text=True, capture_output=True, timeout=15)
    if result.returncode:
        raise UnsafeFixture('Cannot inspect loaded unit: ' + unit + ': ' + result.stderr)
    values = {}
    for line in result.stdout.splitlines():
        if '=' not in line:
            continue
        key, value = line.split('=', 1)
        if key in values and key in EXEC_FIELDS:
            values[key] += ' ' + value
        elif key in values:
            raise UnsafeFixture('Duplicate manager property: ' + key)
        else:
            values[key] = value
    for field in fields:
        if field in EXEC_FIELDS:
            values.setdefault(field, '')  # systemctl omits empty Exec command arrays.
    if set(values) != set(fields):
        raise UnsafeFixture('Incomplete manager response for ' + unit)
    return values

def protected_name(unit):
    return unit.startswith(('microstructure-', 'mce-'))

class FixtureBoundary:
    def __init__(self, protected_units, audit_path):
        self.protected_units = tuple(protected_units)
        self.audit_path = Path(audit_path)
        self.registered = {}
        self.audit = []
        self.baseline = self.snapshot()
        self.save()

    def snapshot(self):
        return {unit: query(unit, STATE_FIELDS) for unit in self.protected_units}

    def unchanged(self):
        current = self.snapshot()
        if current != self.baseline:
            self.audit.append({'result': 'PRODUCTION_IDENTITY_CHANGED', 'current': current})
            self.save()
            raise UnsafeFixture('Protected production service identity changed; aborting validation')
        return current

    def save(self):
        self.audit_path.write_text(json.dumps({'baseline': self.baseline, 'checks': self.audit}, indent=2) + '\n')

    def register(self, unit, files, commands):
        if not re.fullmatch(r'(?:mce-gate-c-observation-maintenance-[a-z-]+-[0-9a-f]+|mce-duration(?:-guard)?@maintenance-acceptance-[0-9a-f]+|maintenance-negative-[a-z-]+-[0-9a-f]+)\.service', unit):
            raise UnsafeFixture('Unit is not an explicit disposable acceptance fixture: ' + unit)
        fingerprints = {}
        for filename in files:
            path = Path(filename)
            base = Path('/run/systemd/system')
            if path.is_symlink() or not path.is_file() or not (path == base / unit or
                    (path.parent == base / (unit + '.d') and path.suffix == '.conf')):
                raise UnsafeFixture('Unexpected fixture definition path: ' + str(path))
            fingerprints[str(path)] = hashlib.sha256(path.read_bytes()).hexdigest()
        if not fingerprints:
            raise UnsafeFixture('Fixture requires fingerprinted runtime definitions: ' + unit)
        self.registered[unit] = (fingerprints, {field: list(argv) for field, argv in commands.items()})

    def check_registered(self, unit):
        files, expected_commands = self.registered[unit]
        for filename, digest in files.items():
            path = Path(filename)
            if path.is_symlink() or not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != digest:
                raise UnsafeFixture('Fixture definition changed after registration: ' + filename)
        actual = query(unit, EXEC_FIELDS)
        for field in EXEC_FIELDS:
            entries = re.findall(r'path=(.*?) ; argv\[\]=(.*?) ; ignore_errors=', actual[field])
            commands = [command for _, command in entries]
            # Reject unsupported manager output rather than treating it as empty.
            if actual[field] and not commands:
                raise UnsafeFixture('Cannot decode loaded command: ' + field)
            if commands != expected_commands.get(field, []) or any(path != command.split(' ', 1)[0] for path, command in entries):
                raise UnsafeFixture('Loaded fixture command differs from allowlist: ' + field + ': ' + repr((commands, expected_commands.get(field, []))))

    def assert_safe(self, unit):
        self.unchanged()
        if unit not in self.registered:
            raise UnsafeFixture('Unregistered fixture start refused: ' + unit)
        # Cleanup and conflicts propagate stops differently from start dependencies.
        todo = [(unit, [unit], False), (unit, [unit], True)]
        seen = set()
        checked = set()
        while todo:
            name, trail, stopping = todo.pop()
            if (name, stopping) in seen:
                continue
            if name in self.protected_units or (protected_name(name) and name not in self.registered):
                raise UnsafeFixture('Production dependency refused: ' + ' -> '.join(trail))
            seen.add((name, stopping))
            if len(seen) > 512:
                raise UnsafeFixture('Dependency inspection exceeded bound')
            values = query(name, ('Id', 'Names', 'LoadState', 'ActiveState', 'OnFailureJobMode', 'OnSuccessJobMode',
                                  *EDGES, *STOP_EDGES, *ACTION_FIELDS, 'Conflicts', 'ConflictedBy'))
            identity = values.pop('Id')
            aliases = (identity, *values.pop('Names').split())
            if not identity or any(alias in self.protected_units or (protected_name(alias) and alias not in self.registered) for alias in aliases):
                raise UnsafeFixture('Production alias refused: ' + ' -> '.join(trail + [identity]))
            load_state = values.pop('LoadState')
            if load_state in ('not-found', 'masked') and name not in self.registered and values['ActiveState'] in ('inactive', 'failed'):
                continue  # A masked unit may still be active; never assume it is inert.
            if load_state != 'loaded':
                raise UnsafeFixture('Dependency cannot be inspected: ' + name)
            if any(values[field] != 'none' for field in ACTION_FIELDS):
                raise UnsafeFixture('Non-default manager action refused: ' + ' -> '.join(trail))
            if any(values[field] not in ('replace', 'fail') for field in ('OnFailureJobMode', 'OnSuccessJobMode')):
                raise UnsafeFixture('Unsafe handler job mode refused: ' + name)
            if identity != name:
                todo.append((identity, trail + [identity], stopping))
            if name in self.registered and name not in checked:
                self.check_registered(name)
                checked.add(name)
                todo.append((name, trail, True))
            for edge in (STOP_EDGES if stopping else EDGES):
                todo.extend((dependency, trail + [dependency], stopping) for dependency in values[edge].split())
            for edge in (('OnFailure', 'OnSuccess') if stopping else ('Conflicts', 'ConflictedBy')):
                todo.extend((dependency, trail + [dependency], not stopping) for dependency in values[edge].split())
        self.audit.append({'unit': unit, 'result': 'START_ADMITTED', 'dependencies_inspected': len(seen), 'loaded_commands_allowlisted': True})
        self.save()

    def start(self, unit, timeout=40):
        self.assert_safe(unit)
        try:
            return subprocess.run(['systemctl', 'start', unit], text=True, capture_output=True, timeout=timeout)
        finally:
            self.unchanged()
            self.audit.append({'unit': unit, 'result': 'PRODUCTION_IDENTITY_UNCHANGED_AFTER_START'})
            self.save()

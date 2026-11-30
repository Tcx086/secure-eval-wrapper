"""Portable boundary regressions and opt-in disposable systemd validation only."""
import hashlib
import importlib.machinery
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import types
import unittest
from unittest.mock import Mock, patch
import uuid

import fixture_safety as safety


class AdmissionTests(unittest.TestCase):
    def setUp(self):
        self.admit = Mock(return_value={'result': 'PASS'})
        loader = Mock()
        loader.create_module.return_value = None
        loader.exec_module.side_effect = lambda module: setattr(module, 'maintenance_admission', self.admit)
        pinned = importlib.util.spec_from_loader('pinned_linux_collector', loader, origin='fixture')
        self.adapter = types.ModuleType('external_admission')
        source = importlib.machinery.SourceFileLoader('external_admission', str(Path(__file__).with_name('external-admission.py')))
        exists=Path.exists
        with patch.object(Path,'exists',autospec=True,side_effect=lambda path:False if str(path)=='/etc/acquisition-maintenance/source.json' else exists(path)), \
             patch('importlib.util.spec_from_file_location', return_value=pinned), \
             patch.object(sys, 'path', list(sys.path)), patch.object(sys, 'dont_write_bytecode', True):
            source.exec_module(self.adapter)
        self.assertEqual(self.adapter.SHA, '278971699e2c36d70d82c4bde2f995467c9e000c')

    def invoke(self, *args, current=None):
        with patch.object(sys, 'argv', ['external-admission.py', *args]), \
             patch.object(self.adapter, 'read_trusted', return_value=current) as read, \
             patch('sys.stdout', new_callable=io.StringIO) as output:
            self.adapter.main()
        return read, json.loads(output.getvalue())

    def test_factory_owner_active_and_readiness_use_the_pinned_api(self):
        for readiness in (False, True):
            with self.subTest(readiness=readiness):
                _, result = self.invoke('factory-owner', '--unit', 'microstructure-collector.service',
                    '--config', '/etc/microstructure/collector.json', *(['--readiness'] if readiness else []),
                    current={'duration_ms': 3600000, 'shutdown_seconds': 120})
                self.admit.assert_called_with({'duration_ms': 3600000, 'shutdown_seconds': 120,
                    'service_unit': 'microstructure-collector.service'}, active=not readiness)
                self.assertEqual(result['scope'], 'MAINTENANCE_ONLY_NOT_ACQUISITION_AUTHORIZATION')
                self.assertEqual(result['readiness_only'], readiness)

    def test_campaign_preserves_original_duration_and_shutdown_allowance(self):
        self.invoke('factory-campaign', '--unit', 'microstructure-campaign.service', '--config',
            '/etc/microstructure/campaign.json', current={'profile': {'mode': 'bounded',
            'duration_seconds': 3600, 'finalization_seconds': 30, 'shutdown_seconds': 120}})
        self.admit.assert_called_once_with({'duration_ms': 3600000, 'shutdown_seconds': 300,
            'service_unit': 'microstructure-campaign.service'}, active=True)
        with self.assertRaisesRegex(ValueError, 'Unknown campaign mode'):
            self.invoke('factory-campaign', '--unit', 'microstructure-campaign.service', '--config',
                '/etc/microstructure/campaign.json', current={'profile': {'mode': 'unbounded'}})

    def test_continuous_campaign_uses_lease_gated_activation_not_an_infinite_requested_duration(self):
        self.invoke('factory-campaign','--unit','microstructure-campaign.service','--config',
            '/etc/microstructure/campaign.json',current={'profile':{'mode':'continuous','duration_seconds':None,'segment_seconds':86400}})
        self.admit.assert_called_once_with({'duration_ms':60000,'shutdown_seconds':120,
            'service_unit':'microstructure-campaign.service'},active=True)

    def test_mce_requires_the_exact_run_instance(self):
        for kind, prefix, shutdown in (('mce-worker', 'mce-duration@', 20), ('mce-guard', 'mce-duration-guard@', 30)):
            with self.subTest(kind=kind):
                read, _ = self.invoke(kind, '--unit', prefix + 'run-1.service', '--run-id', 'run-1',
                    current={'duration_seconds': 3600})
                self.assertEqual(read.call_args.args[0].name, 'run-1.json')
                self.admit.assert_called_with({'duration_ms': 3600000, 'shutdown_seconds': shutdown,
                    'service_unit': prefix + 'run-1.service'}, active=True)
                for unit in (prefix + 'another-run.service', prefix + 'run-1.service.extra'):
                    with self.assertRaisesRegex(ValueError, 'MCE service'):
                        self.invoke(kind, '--unit', unit, '--run-id', 'run-1', current={'duration_seconds': 1})
                self.invoke(kind, '--unit', prefix + 'fixture.service', '--run-id', 'run-1', '--readiness',
                    current={'duration_seconds': 3600})
                self.assertFalse(self.admit.call_args.kwargs['active'])

    def test_invalid_inputs_and_admission_failure_never_pass(self):
        for args in (
            ('factory-owner', '--unit', 'arbitrary.service', '--config', '/etc/microstructure/collector.json'),
            ('factory-owner', '--unit', 'microstructure-collector.service', '--config', '/tmp/collector.json'),
            ('mce-worker', '--unit', 'mce-duration@x.service', '--run-id', '../x')):
            with self.subTest(args=args), self.assertRaises(ValueError):
                self.invoke(*args)
        self.admit.assert_not_called()
        self.admit.side_effect = ValueError('pinned policy rejected')
        with self.assertRaisesRegex(ValueError, 'pinned policy rejected'):
            self.invoke('factory-owner', '--unit', 'microstructure-collector.service', '--config',
                '/etc/microstructure/collector.json', current={'duration_ms': 1, 'shutdown_seconds': 120})

    def test_config_trust_is_checked_before_reading(self):
        loader = Mock()
        policy = types.SimpleNamespace(trusted=Mock(side_effect=ValueError('untrusted')))
        with patch.object(self.adapter.importlib.machinery, 'SourceFileLoader', return_value=loader), \
             patch.object(self.adapter.importlib.util, 'spec_from_loader'), \
             patch.object(self.adapter.importlib.util, 'module_from_spec', return_value=policy), \
             patch.object(Path, 'read_text') as read:
            with self.assertRaisesRegex(ValueError, 'untrusted'):
                self.adapter.read_trusted(Path('/etc/microstructure/collector.json'))
            read.assert_not_called()
            policy.trusted.assert_called_once()


class BoundaryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix='fixture-boundary-')
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.unit = 'maintenance-negative-safe-abcd.service'
        self.peer = 'mce-duration@maintenance-acceptance-abcd.service'
        self.production = 'microstructure-collector.service'
        self.graph = {}
        self.state = {field: 'unchanged' for field in safety.STATE_FIELDS}
        mocked = patch.object(safety, 'query', side_effect=self.query)
        mocked.start(); self.addCleanup(mocked.stop)
        self.boundary = safety.FixtureBoundary([self.production], self.root / 'audit.json')
        self.register(self.unit)

    def query(self, name, fields):
        if fields == safety.STATE_FIELDS:
            return dict(self.state)
        values = {field: '' for field in fields}
        values.update({field: 'none' for field in safety.ACTION_FIELDS if field in fields})
        values.update({field: 'replace' for field in ('OnFailureJobMode', 'OnSuccessJobMode') if field in fields})
        if 'ActiveState' in values:
            values['ActiveState'] = 'inactive'
        values.update({field: value for field, value in self.graph.get(name, {}).items() if field in fields})
        if 'LoadState' in values:
            values['LoadState'] = self.graph.get(name, {}).get('LoadState', 'loaded')
        if 'Id' in values:
            values['Id'] = self.graph.get(name, {}).get('Id', name)
        return values

    def register(self, unit):
        path = self.root / unit
        path.write_bytes(b'harmless definition')
        self.boundary.registered[unit] = ({str(path): hashlib.sha256(path.read_bytes()).hexdigest()}, {})

    def test_start_invokes_only_the_registered_fixture_and_records_identity(self):
        with patch.object(safety.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0)) as run:
            self.boundary.start(self.unit)
        self.assertEqual(run.call_args.args[0], ['systemctl', 'start', self.unit])
        self.assertEqual(json.loads((self.root / 'audit.json').read_text())['checks'][-1]['result'],
                         'PRODUCTION_IDENTITY_UNCHANGED_AFTER_START')

    def test_production_start_failure_and_stop_dependencies_are_rejected(self):
        for edge in ('Requires', 'Wants', 'OnFailure', 'OnSuccess', 'Conflicts', 'PropagatesStopTo', 'ConsistsOf', 'BoundBy', 'RequiredBy'):
            with self.subTest(edge=edge), patch.object(safety.subprocess, 'run') as run:
                self.graph[self.unit] = {edge: self.production}
                with self.assertRaises(safety.UnsafeFixture):
                    self.boundary.start(self.unit)
                run.assert_not_called()

    def test_indirect_dependencies_and_aliases_cannot_reach_production(self):
        self.graph[self.unit] = {'Requires': 'ordinary.service'}
        self.graph['ordinary.service'] = {'OnFailure': self.production}
        with self.assertRaises(safety.UnsafeFixture):
            self.boundary.assert_safe(self.unit)
        self.graph['ordinary.service'] = {'Id': self.production}
        with self.assertRaises(safety.UnsafeFixture):
            self.boundary.assert_safe(self.unit)
        self.graph['ordinary.service'] = {'Names': 'ordinary.service ' + self.production}
        with self.assertRaises(safety.UnsafeFixture):
            self.boundary.assert_safe(self.unit)
        self.graph[self.unit] = {'Conflicts': 'ordinary.service'}
        self.graph['ordinary.service'] = {'PropagatesStopTo': self.production}
        with self.assertRaises(safety.UnsafeFixture):
            self.boundary.assert_safe(self.unit)

    def test_transitive_registered_commands_and_fingerprints_are_rechecked(self):
        self.register(self.peer)
        self.graph[self.unit] = {'Requires': self.peer}
        self.graph[self.peer] = {'ExecStart': '{ path=/bin/false ; argv[]=/bin/false ; ignore_errors=no ; }'}
        with self.assertRaises(safety.UnsafeFixture):
            self.boundary.assert_safe(self.unit)
        self.graph[self.peer] = {}
        (self.root / self.peer).write_bytes(b'changed after registration')
        with self.assertRaises(safety.UnsafeFixture):
            self.boundary.assert_safe(self.unit)

    def test_command_parser_and_missing_load_state_fail_closed(self):
        for values in ({'ExecStart': 'unsupported manager output'}, {'LoadState': 'error'}):
            with self.subTest(values=values):
                self.graph[self.unit] = values
                with self.assertRaises(safety.UnsafeFixture):
                    self.boundary.assert_safe(self.unit)

    def test_executable_override_and_manager_reboot_actions_are_rejected(self):
        self.boundary.registered[self.unit][1]['ExecStart'] = ['/usr/bin/true']
        self.graph[self.unit] = {'ExecStart': '{ path=/usr/bin/evil ; argv[]=/usr/bin/true ; ignore_errors=no ; }'}
        with self.assertRaises(safety.UnsafeFixture):
            self.boundary.assert_safe(self.unit)
        for field in safety.ACTION_FIELDS:
            self.graph[self.unit] = {field: 'reboot'}
            with self.subTest(field=field), self.assertRaises(safety.UnsafeFixture):
                self.boundary.assert_safe(self.unit)
        for field in ('OnFailureJobMode', 'OnSuccessJobMode'):
            self.graph[self.unit] = {field: 'isolate'}
            with self.subTest(field=field), self.assertRaises(safety.UnsafeFixture):
                self.boundary.assert_safe(self.unit)

    def test_identity_drift_and_unregistered_starts_are_rejected(self):
        with self.assertRaises(safety.UnsafeFixture):
            self.boundary.assert_safe(self.production)
        self.state['InvocationID'] = 'replacement'
        with patch.object(safety.subprocess, 'run') as run, self.assertRaises(safety.UnsafeFixture):
            self.boundary.start(self.unit)
        run.assert_not_called()

    def test_missing_optional_dependencies_are_skipped_but_root_must_be_loaded(self):
        self.graph[self.unit] = {'Wants': 'absent.service'}
        for state in ('not-found', 'masked'):
            with self.subTest(state=state):
                self.graph['absent.service'] = {'LoadState': state}
                self.boundary.assert_safe(self.unit)
                self.graph[self.unit]['LoadState'] = state
                with self.assertRaises(safety.UnsafeFixture):
                    self.boundary.assert_safe(self.unit)
                self.graph[self.unit].pop('LoadState')
                self.graph['absent.service']['ActiveState'] = 'active'
                with self.assertRaises(safety.UnsafeFixture):
                    self.boundary.assert_safe(self.unit)

    def test_registration_refuses_wrong_namespace_and_paths(self):
        for unit, files in ((self.production, []), (self.unit, []),
                            (self.unit, [self.root / self.unit]),
                            (self.unit, ['/run/systemd/system/' + self.unit + '.d/../../production.service'])):
            with self.subTest(unit=unit, files=files), self.assertRaises(safety.UnsafeFixture):
                self.boundary.register(unit, files, {})


class QueryTests(unittest.TestCase):
    def test_manager_errors_and_incomplete_properties_fail_closed(self):
        for result in (subprocess.CompletedProcess([], 1, '', 'unavailable'),
                       subprocess.CompletedProcess([], 0, 'LoadState=loaded\n', ''),
                       subprocess.CompletedProcess([], 0, 'LoadState=loaded\nLoadState=loaded\n', '')):
            with self.subTest(result=result), patch.object(safety.subprocess, 'run', return_value=result), \
                 self.assertRaises(safety.UnsafeFixture):
                safety.query('fixture.service', ('LoadState', 'Requires'))


@unittest.skipUnless(sys.platform == 'linux' and os.environ.get('MAINTENANCE_SYSTEMD_TEST') == '1', 'Opt-in isolated Linux systemd only')
class SystemdTests(unittest.TestCase):
    def test_real_loaded_commands_and_negative_dependencies_preserve_sentinel(self):
        token = uuid.uuid4().hex
        sentinel = 'microstructure-fixture-sentinel-' + token + '.service'
        safe = 'maintenance-negative-safe-' + token + '.service'
        bad = 'maintenance-negative-unsafe-' + token + '.service'
        paths = {unit: Path('/run/systemd/system') / unit for unit in (sentinel, safe, bad)}
        self.assertFalse(any(path.exists() or path.is_symlink() for path in paths.values()))
        # Avoid system.slice's implicit shutdown conflicts on newer systemd.
        # The root slice adds no service activation or shutdown dependencies.
        def definition(unit, extra='', command='/usr/bin/true', service_type='oneshot'):
            paths[unit].write_text('[Unit]\nDefaultDependencies=no\n' + extra + '\n[Service]\nSlice=-.slice\nStandardOutput=null\nStandardError=null\nType=' + service_type + '\nExecStart=' + command + '\n')
            subprocess.run(['systemctl', 'daemon-reload'], check=True, timeout=15)
        try:
            definition(sentinel, command='/usr/bin/sleep 120', service_type='simple')
            subprocess.run(['systemctl', 'start', sentinel], check=True, timeout=10)
            definition(safe)
            with tempfile.TemporaryDirectory() as temp:
                boundary = safety.FixtureBoundary([sentinel], Path(temp) / 'audit.json')
                boundary.register(safe, [paths[safe]], {'ExecStart': ['/usr/bin/true']})
                self.assertEqual(boundary.start(safe).returncode, 0)
                for extra, command in (('Requires=' + sentinel, '/usr/bin/true'),
                                       ('OnFailure=' + sentinel, '/usr/bin/true'),
                                       ('Conflicts=' + sentinel, '/usr/bin/true'),
                                       ('', '/usr/bin/false')):
                    with self.subTest(extra=extra, command=command):
                        definition(bad, extra, command)
                        boundary.register(bad, [paths[bad]], {'ExecStart': ['/usr/bin/true']})
                        with self.assertRaises(safety.UnsafeFixture):
                            boundary.assert_safe(bad)
                        boundary.unchanged()
        finally:
            subprocess.run(['systemctl', 'stop', safe, sentinel], capture_output=True, timeout=15)
            for path in paths.values():
                path.unlink(missing_ok=True)
            subprocess.run(['systemctl', 'daemon-reload'], check=True, timeout=15)


if __name__ == '__main__':
    unittest.main()

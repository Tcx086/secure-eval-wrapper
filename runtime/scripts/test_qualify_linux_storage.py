"""Nonprivileged harness regressions: all device/systemd operations are simulated."""
from contextlib import ExitStack
from datetime import datetime
import ast
import json
import os
from pathlib import Path
import signal
import stat
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import qualify_linux_storage as fixture


@unittest.skipUnless(os.name == 'posix', 'POSIX atomic evidence writes')
class DiagnosticTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.base = Path(self.stack.enter_context(tempfile.TemporaryDirectory())) / (fixture.PREFIX + 'c' * 32)
        self.base.mkdir()
        self.unit = self.base.name + '-valid.service'
        self.stack.enter_context(fixture.diagnostic_scope(self.base))
        self.args = ['systemd-run', '--unit', self.unit, '-p', 'User=nobody', '/usr/bin/python3']
        self.show = 'LoadState=loaded\nActiveState=failed\nSubState=failed\nResult=exit-code\nMainPID=0\nExecMainCode=1\nExecMainStatus=1'
        self.journal = ''
        self.calls = []

    def simulate(self, args, **kwargs):
        self.calls.append((args, kwargs))
        if args[0] == 'systemd-run':
            raise self.error
        if args[0] == 'systemctl':
            return subprocess.CompletedProcess(args, 0, self.show, '')
        self.assertEqual(args[0], 'journalctl')
        if isinstance(self.journal, BaseException):
            raise self.journal
        return subprocess.CompletedProcess(args, 0, self.journal, '')

    def launch_failure(self, stdout='', stderr='failed', args=None):
        args = args or self.args
        self.error = subprocess.CalledProcessError(1, args, output=stdout, stderr=stderr)
        with patch.object(fixture.subprocess, 'run', side_effect=self.simulate):
            with self.assertRaises(subprocess.CalledProcessError) as caught:
                fixture.command(*args)
        self.assertIs(caught.exception, self.error)
        self.assertEqual(caught.exception.stdout, stdout)
        self.assertEqual(caught.exception.stderr, stderr)
        return json.loads(next(self.base.glob('command-failure-*.json')).read_text())

    def test_stderr_and_original_exception_preserved_with_context(self):
        record = self.launch_failure(stderr='Failed to start transient service')
        self.assertEqual(record['returncode'], 1)
        self.assertEqual(record['executable'], 'systemd-run')
        self.assertIn('User=nobody', record['command']['text'])
        self.assertEqual(record['scenario'], 'valid')
        self.assertEqual(record['unit'], self.unit)
        self.assertIsNotNone(datetime.fromisoformat(record['timestamp']).tzinfo)
        self.assertEqual(record['stderr']['text'], 'Failed to start transient service')
        self.assertEqual(record['systemd']['properties']['ExecMainStatus'], '1')
        self.assertEqual(record['classification']['category'], 'UNIT STARTUP FAILURE')
        self.assertIn('_PID=1', self.calls[-1][0])
        self.assertTrue(any(arg.startswith('--grep=') for arg in self.calls[-1][0]))
        self.assertTrue(all(call[1]['timeout'] <= 2 for call in self.calls[1:]))
        self.assertEqual([call[0][0] for call in self.calls], ['systemd-run', 'systemctl', 'journalctl', 'journalctl'])

    def test_stdout_only_failure_is_preserved(self):
        record = self.launch_failure(stdout='launcher detail on stdout', stderr='')
        self.assertEqual(record['stdout']['text'], 'launcher detail on stdout')
        self.assertEqual(record['stderr']['text'], '')

    def test_disappeared_unit_is_absent_not_success(self):
        self.show = 'LoadState=not-found\nActiveState=inactive\nResult=success\nExecMainStatus=0'
        record = self.launch_failure(stderr='')
        self.assertEqual(record['systemd']['unit_presence'], 'absent')
        self.assertEqual(record['classification']['category'], 'UNKNOWN FAILURE')
        self.assertEqual(record['returncode'], 1)

    def test_property_rejection_persists_even_when_unit_never_exists(self):
        self.show = 'LoadState=not-found'
        record = self.launch_failure(stderr='Unknown assignment: ExampleProperty=yes')
        self.assertEqual(record['classification']['category'], 'UNIT PROPERTY REJECTION')
        self.assertIn('ExampleProperty', record['classification']['evidence'])

    def test_explicit_classifications_require_supporting_evidence(self):
        for message, category in (
            ('Failed at step NAMESPACE spawning worker', 'SANDBOX FAILURE'),
            ('Dependency example.mount failed', 'MOUNT DEPENDENCY FAILURE'),
            ('Failed at step EXEC spawning worker', 'EXECUTION FAILURE'),
            ('Invalid argument', 'UNKNOWN FAILURE'),
        ):
            with self.subTest(message=message):
                result = fixture.failure_classification({}, message)
                self.assertEqual(result['category'], category)
                if category != 'UNKNOWN FAILURE':
                    self.assertIn(result['evidence'], message)

    def test_journal_exception_does_not_mask_launch_error(self):
        self.journal = OSError('journal unavailable')
        record = self.launch_failure(stderr='original launch failure')
        self.assertEqual(record['stderr']['text'], 'original launch failure')
        self.assertEqual(record['systemd']['journal']['error_type'], 'OSError')
        self.assertEqual(record['systemd']['manager']['error_type'], 'OSError')

    def test_nonzero_journal_and_show_are_inspection_failures(self):
        self.error = subprocess.CalledProcessError(1, self.args, stderr='launch failed')
        replies = [self.error] + [subprocess.CompletedProcess([], 1, '', 'Unknown property in diagnostic query')] * 3
        with patch.object(fixture.subprocess, 'run', side_effect=replies):
            with self.assertRaises(subprocess.CalledProcessError) as caught:
                fixture.command(*self.args)
        self.assertIs(caught.exception, self.error)
        record = json.loads(next(self.base.glob('command-failure-*.json')).read_text())
        self.assertEqual(record['systemd']['unit_presence'], 'unknown')
        self.assertEqual(record['systemd']['journal']['returncode'], 1)
        self.assertEqual(record['classification']['category'], 'UNKNOWN FAILURE')

    def test_snapshot_queries_share_one_deadline(self):
        with patch.object(fixture.time, 'monotonic', side_effect=[0, 1, 4, 6]), \
                patch.object(fixture.subprocess, 'run', side_effect=self.simulate):
            snapshot = fixture.systemd_failure_snapshot(self.unit, self.args)
        self.assertEqual([call[1]['timeout'] for call in self.calls], [2, 1])
        self.assertIn('deadline', snapshot['manager']['error']['text'])

    def test_malformed_environment_and_missing_executable_keep_original_error(self):
        args = ['missing-tool', '-p', "Environment=API_TOKEN='broken-secret"]
        error = FileNotFoundError('missing executable')
        with patch.object(fixture.subprocess, 'run', side_effect=error):
            with self.assertRaises(FileNotFoundError) as caught:
                fixture.command(*args)
        self.assertIs(caught.exception, error)
        record = json.loads(next(self.base.glob('command-failure-*.json')).read_text())
        self.assertNotIn('broken-secret', json.dumps(record))
        self.assertEqual(record['error']['text'], 'missing executable')

    def test_sensitive_arguments_and_outputs_are_redacted(self):
        secrets = ['argument-secret', 'environment-secret', 'custom-env-secret', 'private-file',
                   'header-secret', 'json-secret', 'url-secret', 'pem-secret', 'cookie-secret']
        args = self.args + ['--token', secrets[0], '-i', '/tmp/' + secrets[3],
                            '-p', 'Environment=CUSTOM_VALUE=' + secrets[2]]
        output = '\n'.join([secrets[0], secrets[1], secrets[2], '/tmp/' + secrets[3],
            'Authorization: Bearer ' + secrets[4], '{"password": "' + secrets[5] + '"}',
            'https://user:' + secrets[6] + '@example.invalid/',
            '-----BEGIN OPENSSH ' + 'PRIVATE KEY-----\n' + secrets[7] + '\n-----END OPENSSH PRIVATE KEY-----',
            'Cookie: session=' + secrets[8]])
        self.journal = output
        with patch.dict(os.environ, {'QUALIFICATION_SECRET': secrets[1]}):
            record = self.launch_failure(stderr=output, args=args)
        persisted = json.dumps(record)
        for secret in secrets:
            self.assertNotIn(secret, persisted)
        self.assertIn('[REDACTED', persisted)
        self.assertIn('User=nobody', record['command']['text'])
        self.assertEqual(self.error.stderr, output)

    def test_large_output_is_bounded_after_redaction(self):
        output = '界' * fixture.DIAGNOSTIC_BYTES + ' token=end-secret'
        self.journal = output
        record = self.launch_failure(stdout=output, stderr=output)
        for field in (record['stdout'], record['stderr'], record['systemd']['journal']['stdout']):
            self.assertLessEqual(len(field['text'].encode()), fixture.DIAGNOSTIC_BYTES)
            self.assertTrue(field['truncated'])
        self.assertNotIn('end-secret', json.dumps(record))

    def test_evidence_write_failure_cannot_mask_original(self):
        self.error = subprocess.CalledProcessError(1, self.args, stderr='original')
        with patch.object(fixture.subprocess, 'run', side_effect=self.simulate), \
                patch.object(fixture, 'save', side_effect=OSError('disk error')):
            with self.assertRaises(subprocess.CalledProcessError) as caught:
                fixture.command(*self.args)
        self.assertIs(caught.exception, self.error)

    def test_core_record_survives_snapshot_failure(self):
        with patch.object(fixture, 'systemd_failure_snapshot', side_effect=RuntimeError('snapshot failure')):
            record = self.launch_failure(stderr='retained before snapshot')
        self.assertEqual(record['stderr']['text'], 'retained before snapshot')

    def test_timeout_preserves_partial_output_and_exception(self):
        error = subprocess.TimeoutExpired(['udevadm', 'settle'], 40, output=b'partial', stderr=b'timeout detail')
        with patch.object(fixture.subprocess, 'run', side_effect=error):
            with self.assertRaises(subprocess.TimeoutExpired) as caught:
                fixture.command('udevadm', 'settle')
        self.assertIs(caught.exception, error)
        record = json.loads(next(self.base.glob('command-failure-*.json')).read_text())
        self.assertIsNone(record['returncode'])
        self.assertEqual(record['stdout']['text'], 'partial')

    def test_success_and_unchecked_failure_keep_completed_process(self):
        for status in (0, 1):
            response = subprocess.CompletedProcess(['findmnt'], status, 'output', 'detail')
            with patch.object(fixture.subprocess, 'run', return_value=response) as run:
                self.assertIs(fixture.command('findmnt', check=False), response)
            self.assertFalse(run.call_args.kwargs['check'])
            self.assertEqual(len(list(self.base.glob('command-failure-*.json'))), status)

    def test_successful_launch_does_not_collect_diagnostics(self):
        response = subprocess.CompletedProcess(self.args, 0, 'started', '')
        with patch.object(fixture.subprocess, 'run', return_value=response) as run:
            self.assertIs(fixture.command(*self.args), response)
        self.assertEqual(run.call_count, 1)
        self.assertTrue(run.call_args.kwargs['check'])
        self.assertEqual(list(self.base.iterdir()), [])


class SignalTests(unittest.TestCase):
    def setUp(self):
        self.base = Path('/var/tmp/' + fixture.PREFIX + 'a' * 32)
        self.identity = dict(token='a' * 32, user='nobody')
        self.unit = self.base.name + '-race.service'
        self.info = dict(Id=self.unit, LoadState='loaded', ActiveState='active', MainPID='123',
                         ControlGroup='/system.slice/' + self.unit, Transient='yes', Restart='no',
                         Description='storage-qualification:' + 'a' * 32, User='nobody', InvocationID='one')

    def test_zero_negative_and_exited_targets_never_deliver(self):
        for changes in ({'MainPID': '0'}, {'MainPID': '-5'}, {'MainPID': '1'},
                        {'ActiveState': 'inactive'}, {'LoadState': 'not-found'}):
            with self.subTest(changes=changes), patch.object(fixture, 'properties', return_value=self.info | changes), \
                    patch.object(fixture, 'command') as command:
                with self.assertRaisesRegex(RuntimeError, 'TARGET_DISAPPEARED'):
                    fixture.signal_main(self.base, self.identity, self.unit, 'STOP')
                command.assert_not_called()

    def test_foreign_identity_never_delivers(self):
        for changes in ({'Description': 'other'}, {'Transient': 'no'}, {'Restart': 'always'},
                        {'User': 'root'}, {'ControlGroup': '/ssh.service'}, {'Id': 'other.service'}):
            with self.subTest(changes=changes), patch.object(fixture, 'properties', return_value=self.info | changes), \
                    patch.object(fixture, 'command') as command:
                with self.assertRaisesRegex(RuntimeError, 'foreign'):
                    fixture.signal_main(self.base, self.identity, self.unit, 'STOP')
                command.assert_not_called()

    def test_exit_between_inspection_and_delivery_is_explicit(self):
        for returncode in (0, 1):
            with self.subTest(returncode=returncode), \
                    patch.object(fixture, 'properties', side_effect=[self.info, {'LoadState': 'not-found'}]), \
                    patch.object(fixture, 'command', return_value=SimpleNamespace(returncode=returncode, stderr='gone')) as command:
                with self.assertRaisesRegex(RuntimeError, 'TARGET_DISAPPEARED'):
                    fixture.signal_main(self.base, self.identity, self.unit, 'STOP')
                self.assertEqual(command.call_args.args[-1], self.unit)

    def test_valid_target_scopes_both_signals_to_manager(self):
        with patch.object(fixture, 'properties', return_value=self.info), \
                patch.object(fixture, 'command', return_value=SimpleNamespace(returncode=0, stderr='')) as command:
            with fixture.suspended(self.base, self.identity, self.unit):
                pass
        self.assertEqual([call.args for call in command.call_args_list], [
            ('systemctl', 'kill', '--kill-whom=main', '--signal=' + sig, self.unit) for sig in ('STOP', 'CONT')])

    def test_changed_invocation_rejected_before_resume(self):
        with patch.object(fixture, 'properties', return_value=self.info | {'InvocationID': 'two'}), \
                patch.object(fixture, 'command') as command:
            with self.assertRaisesRegex(RuntimeError, 'TARGET_CHANGED'):
                fixture.signal_main(self.base, self.identity, self.unit, 'CONT', 'one')
            command.assert_not_called()

    def test_stop_failure_still_attempts_resume(self):
        with patch.object(fixture, 'properties', return_value=self.info), \
                patch.object(fixture, 'command', side_effect=[SimpleNamespace(returncode=1, stderr='failed'),
                                                               SimpleNamespace(returncode=0, stderr='')]) as command:
            with self.assertRaisesRegex(RuntimeError, 'SIGNAL_FAILED'):
                with fixture.suspended(self.base, self.identity, self.unit):
                    self.fail('STOP failed')
        self.assertIn('--signal=CONT', command.call_args.args)

    def test_resume_failure_forces_verified_unit_teardown(self):
        with patch.object(fixture, 'properties', return_value=self.info), \
                patch.object(fixture, 'command', side_effect=[SimpleNamespace(returncode=0, stderr=''),
                                                               SimpleNamespace(returncode=1, stderr='failed')]), \
                patch.object(fixture, 'stop_unit') as stop:
            with self.assertRaisesRegex(RuntimeError, 'SIGNAL_FAILED'):
                with fixture.suspended(self.base, self.identity, self.unit):
                    pass
        stop.assert_called_once_with(self.base, self.identity, self.unit)

    def test_interruption_during_delivery_or_body_attempts_resume(self):
        for during_delivery in (True, False):
            calls = []
            def send(*args, **kwargs):
                calls.append(args[3])
                if during_delivery and len(calls) == 1:
                    raise KeyboardInterrupt()
                return SimpleNamespace(returncode=0, stderr='')
            with self.subTest(delivery=during_delivery), patch.object(fixture, 'properties', return_value=self.info), \
                    patch.object(fixture, 'command', side_effect=send):
                with self.assertRaises(KeyboardInterrupt):
                    with fixture.suspended(self.base, self.identity, self.unit):
                        raise KeyboardInterrupt()
            self.assertEqual(calls, ['--signal=STOP', '--signal=CONT'])

    def test_no_raw_pid_signal_api_in_harness(self):
        tree = ast.parse(fixture.HERE.read_text())
        forbidden = {'kill', 'killpg', 'send_signal', 'pidfd_send_signal'}
        self.assertFalse([node for node in ast.walk(tree) if isinstance(node, ast.Call)
                          and isinstance(node.func, ast.Attribute) and node.func.attr in forbidden])

    def test_retained_admission_completion_does_not_require_a_live_pid(self):
        for info, expected in ((dict(ActiveState='active', SubState='exited', MainPID='0'), True),
                               (dict(ActiveState='active', SubState='running', MainPID='123'), False),
                               (dict(ActiveState='failed'), True)):
            with patch.object(fixture, 'properties', return_value=info):
                self.assertEqual(fixture.completed(self.unit), expected)


@unittest.skipUnless(os.name == 'posix', 'POSIX durability and signal semantics')
class ResourceTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.base = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        self.base = self.base / (fixture.PREFIX + 'b' * 32)
        self.base.mkdir()
        self.identity = dict(base=str(self.base), directory=[self.base.stat().st_dev, self.base.stat().st_ino],
                             token='b' * 32, uuid='11111111-1111-4111-8111-111111111111', user='nobody', image=None)
        # Simulate administrator ownership; the test itself can run as nobody.
        lstat = Path.lstat
        def root_stat(path):
            values = list(lstat(path))
            values[4] = 0
            return os.stat_result(values)
        self.stack.enter_context(patch.object(Path, 'lstat', root_stat))
        self.stack.enter_context(patch.object(fixture, 'fixture_path', side_effect=Path))
        self.stack.enter_context(patch.object(fixture, 'fixture_lock', side_effect=lambda _: ExitStack()))
        self.stack.enter_context(patch.object(fixture, 'resource_budget'))
        self.real_command = fixture.command
        self.stack.enter_context(patch.object(fixture, 'command', side_effect=self.command))
        self.stack.enter_context(patch('linux_collector.cgroup_processes', return_value=[]))
        original_stat = os.stat
        def loop_stat(path, *args, **kwargs):
            if str(path) == '/dev/loop7':
                return SimpleNamespace(st_mode=stat.S_IFBLK, st_rdev=os.makedev(7, 7))
            return original_stat(path, *args, **kwargs)
        self.stack.enter_context(patch.object(os, 'stat', side_effect=loop_stat))
        self.loops = []
        self.mounted = False
        self.unit = None
        self.calls = []
        self.fail_unmount = False
        fixture.save(self.base / 'identity.json', self.identity)

    def command(self, *args, **kwargs):
        args = tuple(str(arg) for arg in args)
        self.calls.append(args)
        code, output = 0, ''
        if args[:2] == ('systemctl', 'show'):
            info = self.unit if self.unit and args[2] == self.unit['Id'] else {'LoadState': 'not-found'}
            output = '\n'.join(f'{key}={value}' for key, value in info.items())
        elif args[:2] == ('systemctl', 'kill'):
            pass
        elif args[:2] == ('systemctl', 'stop'):
            self.unit.update(ActiveState='inactive', MainPID='0', ControlGroup='')
        elif args[0] == 'journalctl':
            output = 'retained fixture journal'
        elif args[:2] == ('losetup', '--json'):
            output = json.dumps(dict(loopdevices=self.loops))
        elif args[:2] == ('losetup', '--detach'):
            self.loops = [loop for loop in self.loops if loop['name'] != args[2]]
        elif args[:2] == ('findmnt', '--json'):
            code = 0 if self.mounted else 1
            if self.mounted:
                output = json.dumps(dict(filesystems=[dict(target=str(self.base / 'hot'), source='/dev/loop7',
                    fstype='ext4', uuid=self.identity['uuid'], **{'maj:min': '7:7'})]))
        elif args[0] == 'findmnt':
            code = 0 if self.mounted else 1
        elif args[0] == 'umount':
            if self.fail_unmount:
                self.fail_unmount = False
                raise RuntimeError('interrupted teardown')
            self.mounted = False
        else:
            raise AssertionError('unexpected external command: ' + repr(args))
        return SimpleNamespace(returncode=code, stdout=output, stderr='')

    def image(self):
        (self.base / 'ext4.img').write_bytes(b'fixture only')
        self.identity['image'] = fixture.file_identity(self.base / 'ext4.img')
        fixture.save(self.base / 'identity.json', self.identity)

    def attach(self):
        image = self.identity['image']
        self.loops = [dict(name='/dev/loop7', **{'back-file': str(self.base / 'ext4.img'),
            'back-ino': image['inode'], 'back-maj:min': f"{os.major(image['device'])}:{os.minor(image['device'])}"})]

    def service(self):
        unit = self.base.name + '-race.service'
        self.unit = dict(Id=unit, LoadState='loaded', ActiveState='active', MainPID='123',
            ControlGroup='/system.slice/' + unit, Transient='yes', Restart='no',
            Description='storage-qualification:' + self.identity['token'], User='nobody', InvocationID='fixture')

    def test_interruptions_at_acquisition_boundaries_reconcile_without_manifest(self):
        boundaries = ('before-image', 'during-image', 'before-loop', 'after-loop', 'before-mount',
                      'after-mount', 'after-service', 'during-injection', 'during-teardown')
        for boundary in boundaries:
            with self.subTest(boundary=boundary):
                self.loops, self.mounted, self.unit = [], False, None
                self.identity['image'] = None
                with fixture.execution_deadline():
                    with self.assertRaisesRegex(RuntimeError, 'interrupted'):
                        with fixture.resources(self.base, self.identity):
                            if boundary == 'during-image':
                                (self.base / 'ext4.img').write_bytes(b'partial image')
                            elif boundary != 'before-image':
                                self.image()
                            if boundary in boundaries[3:]:
                                self.attach()
                            if boundary in boundaries[5:]:
                                self.mounted = True
                            if boundary in boundaries[6:]:
                                self.service()
                            self.fail_unmount = boundary == 'during-teardown'
                            # Includes delivery through the actual SIGTERM handler.
                            signal.raise_signal(signal.SIGTERM)
                result = json.loads((self.base / 'result.json').read_text())
                self.assertEqual(result['result'], 'FAIL')
                self.assertIn('SIGTERM', result['error'])
                if boundary == 'during-teardown':
                    self.assertIn('cleanup_error', result)
                    self.assertTrue(self.loops)
                # Explicit recovery is repeatable, including a damaged progress file.
                (self.base / 'fixture.json').write_text('{incomplete')
                fixture.cleanup(self.base)
                fixture.cleanup(self.base)
                self.assertFalse(self.loops)
                self.assertFalse(self.mounted)
                self.assertEqual(json.loads((self.base / 'cleanup.json').read_text())['result'], 'PASS')

    def test_reused_numeric_loop_is_never_detached(self):
        self.image()
        self.loops = [dict(name='/dev/loop7', **{'back-file': '/other/image', 'back-ino': -1, 'back-maj:min': '8:1'})]
        fixture.cleanup(self.base)
        self.assertTrue(self.loops)
        self.assertFalse(any(call[:2] == ('losetup', '--detach') for call in self.calls))

    def test_failed_launch_records_before_cleanup_and_preserves_evidence(self):
        unit = self.base.name + '-valid.service'
        args = ['systemd-run', '--unit', unit, '--token', 'must-not-persist']
        error = subprocess.CalledProcessError(1, args, stderr='Unknown property Example')
        cleanup = fixture.cleanup_resources
        def inspect_then_cleanup(base):
            self.assertEqual(len(list(base.glob('command-failure-*.json'))), 1)
            cleanup(base)
        replies = [error] + [subprocess.CompletedProcess([], 0, 'LoadState=not-found', '')] * 3
        with patch.object(fixture.subprocess, 'run', side_effect=replies), \
                patch.object(fixture, 'cleanup_resources', side_effect=inspect_then_cleanup):
            with self.assertRaises(subprocess.CalledProcessError) as caught:
                with fixture.resources(self.base, self.identity):
                    self.image(); self.attach()
                    self.real_command(*args)
        self.assertIs(caught.exception, error)
        self.assertFalse(self.loops)
        self.assertEqual(json.loads((self.base / 'cleanup.json').read_text())['result'], 'PASS')
        result = json.loads((self.base / 'result.json').read_text())
        self.assertEqual(result['result'], 'FAIL')
        self.assertIn('CalledProcessError', result['error'])
        before = {path: path.read_bytes() for path in self.base.glob('command-failure-*.json')}
        fixture.cleanup(self.base)
        self.assertTrue(all(path.read_bytes() == value for path, value in before.items()))
        for path in self.base.glob('*.json'):
            self.assertNotIn('must-not-persist', path.read_text())

    def test_repeated_cleanup_preserves_prior_journal_snapshots(self):
        fixture.cleanup(self.base)
        first = {path: path.read_bytes() for path in self.base.glob('*.journal-*.json')}
        fixture.cleanup(self.base)
        self.assertEqual(len(list(self.base.glob('*.journal-*.json'))), 2 * len(first))
        self.assertTrue(all(path.read_bytes() == value for path, value in first.items()))

    def test_backing_inode_mismatch_refuses_detach(self):
        self.image(); self.attach()
        self.loops[0]['back-ino'] += 1
        with self.assertRaisesRegex(RuntimeError, 'foreign loop'):
            fixture.cleanup(self.base)
        self.assertTrue(self.loops)

    def test_foreign_mount_refuses_unmount_and_detach(self):
        self.image(); self.attach()
        self.mounted = True
        self.identity['uuid'] = '22222222-2222-4222-8222-222222222222'
        with self.assertRaisesRegex(RuntimeError, 'foreign filesystem'):
            fixture.cleanup(self.base)
        self.assertTrue(self.mounted)
        self.assertFalse(any(call[0] == 'umount' for call in self.calls))

    def test_foreign_unit_refuses_signals_and_storage_teardown(self):
        self.image(); self.attach(); self.service()
        self.unit['Description'] = 'unrelated service'
        with self.assertRaisesRegex(RuntimeError, 'foreign unit'):
            fixture.cleanup(self.base)
        self.assertFalse(any(call[:2] in (('systemctl', 'kill'), ('systemctl', 'stop'),
                                        ('losetup', '--detach')) for call in self.calls))

    def test_missing_identity_never_acquires_cleanup_authority_from_prefix(self):
        (self.base / 'identity.json').unlink()
        with self.assertRaises(FileNotFoundError):
            fixture.cleanup(self.base)
        self.assertEqual(self.calls, [])

    def test_changed_directory_identity_rejects_cleanup(self):
        self.identity['directory'][1] += 1
        fixture.save(self.base / 'identity.json', self.identity)
        with self.assertRaisesRegex(RuntimeError, 'foreign fixture identity'):
            fixture.cleanup(self.base)
        self.assertEqual(self.calls, [])

    def test_signal_during_teardown_finishes_cleanup_but_run_fails(self):
        cleanup = fixture.cleanup_resources
        def interrupted(base):
            signal.raise_signal(signal.SIGTERM)
            signal.raise_signal(signal.SIGINT)
            cleanup(base)
        with fixture.execution_deadline(), patch.object(fixture, 'cleanup_resources', side_effect=interrupted):
            with self.assertRaisesRegex(RuntimeError, 'interrupted during teardown'):
                with fixture.resources(self.base, self.identity):
                    self.image(); self.attach(); self.service()
        self.assertFalse(self.loops)
        self.assertEqual(json.loads((self.base / 'result.json').read_text())['cleanup_interruptions'],
                         ['SIGTERM', 'SIGINT'])

    def test_unresolved_service_blocks_detach_and_records_failure(self):
        self.image(); self.attach(); self.service()
        with patch.object(fixture, 'stop_unit', side_effect=RuntimeError('occupied cgroup')):
            with self.assertRaisesRegex(RuntimeError, 'occupied cgroup'):
                fixture.cleanup(self.base)
        self.assertTrue(self.loops)
        self.assertEqual(json.loads((self.base / 'cleanup.json').read_text())['result'], 'FAIL')

    def test_deleted_image_cannot_be_mistaken_for_successful_detach(self):
        self.image(); self.attach()
        (self.base / 'ext4.img').unlink()
        with self.assertRaises(RuntimeError):
            fixture.cleanup(self.base)
        self.assertTrue(self.loops)


@unittest.skipUnless(os.name == 'posix', 'POSIX durability and signals')
class PersistenceAndBudgetTests(unittest.TestCase):
    def test_atomic_save_fsyncs_file_and_parent(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'fixture.json'
            with patch.object(os, 'fsync', wraps=os.fsync) as fsync:
                fixture.save(path, {'intent': 'attach'})
            self.assertEqual(fsync.call_count, 2)
            self.assertEqual(json.loads(path.read_text()), {'intent': 'attach'})
            self.assertFalse(path.with_name('fixture.json.new').exists())

    def test_failed_write_preserves_old_manifest(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'fixture.json'
            fixture.save(path, {'old': True})
            with patch.object(os, 'fsync', side_effect=OSError('durability failed')):
                with self.assertRaises(OSError):
                    fixture.save(path, {'new': True})
            self.assertEqual(json.loads(path.read_text()), {'old': True})

    def test_symlink_records_and_temporary_files_are_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            target = base / 'untouched'
            target.write_text('original')
            record = base / 'fixture.json'
            record.symlink_to(target)
            with self.assertRaisesRegex(RuntimeError, 'untrusted'):
                fixture.trusted_json(record)
            (base / 'fixture.json.new').symlink_to(target)
            with self.assertRaises(OSError):
                fixture.save(record, {})
            self.assertEqual(target.read_text(), 'original')

    def test_lock_excludes_concurrent_recovery(self):
        with tempfile.TemporaryDirectory() as directory:
            fstat = os.fstat
            def root_stat(fd):
                values = list(fstat(fd)); values[4] = 0
                return os.stat_result(values)
            with patch.object(os, 'fstat', side_effect=root_stat):
                with fixture.fixture_lock(Path(directory)):
                    with self.assertRaises(BlockingIOError):
                        with fixture.fixture_lock(Path(directory)):
                            self.fail('overlapping cleanup')

    def test_signal_and_whole_run_deadline_handlers_restore(self):
        for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGALRM):
            before = signal.getsignal(sig)
            with patch.object(signal, 'alarm') as alarm:
                with self.assertRaisesRegex(RuntimeError, signal.Signals(sig).name):
                    with fixture.execution_deadline():
                        signal.raise_signal(sig)
            self.assertEqual(signal.getsignal(sig), before)
            self.assertEqual([call.args for call in alarm.call_args_list], [(600,), (0,)])

    def test_sparse_configuration_and_identity_persist_before_mkfs(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(fixture, 'resource_budget'), \
                patch.object(fixture, 'file_identity', return_value={'device': 1, 'inode': 2}):
            base = Path(directory)
            identity = {'uuid': 'fixture'}
            def mkfs(*args):
                self.assertEqual(json.loads((base / 'identity.json').read_text())['image'], identity['image'])
                self.assertEqual((base / 'ext4.img').stat().st_size, 56 * 1024**3)
                self.assertLess((base / 'ext4.img').stat().st_blocks * 512, 1024**2)
                self.assertEqual(args, ('mkfs.ext4', '-q', '-F', '-b', '4096', '-T', 'largefile4', '-m', '0',
                    '-J', 'size=16', '-E', 'lazy_itable_init=0,lazy_journal_init=0,nodiscard', '-U', 'fixture', base / 'ext4.img'))
            with patch.object(fixture, 'command', side_effect=mkfs) as command:
                fixture.format_image(base, identity)
            command.assert_called_once()

    def test_low_backing_capacity_and_excessive_allocation_fail(self):
        base = Path('/simulated')
        with patch.object(os, 'statvfs', return_value=SimpleNamespace(f_bavail=70, f_frsize=1024**3)):
            with self.assertRaisesRegex(RuntimeError, '70 GiB'):
                fixture.resource_budget(base)
        with patch.object(os, 'statvfs', return_value=SimpleNamespace(f_bavail=71, f_frsize=1024**3)), \
                patch.object(Path, 'exists', return_value=True), patch.object(fixture, 'file_identity'), \
                patch.object(Path, 'stat', return_value=SimpleNamespace(st_blocks=fixture.MAX_ALLOCATED // 512 + 1)):
            with self.assertRaisesRegex(RuntimeError, '128 MiB'):
                fixture.resource_budget(base)


if __name__ == '__main__':
    unittest.main()

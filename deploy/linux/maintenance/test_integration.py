"""Temporary files/fake dpkg and opt-in synthetic systemd units only. No host setup."""
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
import uuid

from test_policy import policy, unit, SOURCE

spec = importlib.util.spec_from_file_location('maintenance_install', SOURCE.with_name('install.py'))
setup = importlib.util.module_from_spec(spec)
spec.loader.exec_module(setup)
REPO = SOURCE.parents[3]


def wait_for(predicate):
    end = time.monotonic() + 8
    while time.monotonic() < end:
        if predicate():
            return
        time.sleep(.02)
    raise AssertionError('Synthetic maintenance fixture timed out')


class Fixture(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='maintenance-test-')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)


class FileTests(Fixture):
    def test_full_needrestart_config_blocks_dependency_restarts_and_restores_vendor_policy(self):
        fragment = self.root / 'fragment.conf'
        fragment.write_bytes(SOURCE.with_name('90-acquisition-maintenance.conf').read_bytes())
        config = self.root / 'needrestart.conf'
        config.write_text("$nrconf{restart}='a';\ndo '" + str(fragment) + "';\n1;\n")
        with patch.object(policy, 'NEEDRESTART_CONFIG', config):
            held = policy.needrestart_probe(True)
            self.assertEqual(held.pop('restart'), 'l')
            self.assertEqual(held.pop('defno'), '1')
            self.assertEqual(set(held.values()), {'0'})
            normal = policy.needrestart_probe(False)
            self.assertEqual(normal['restart'], 'a')
            self.assertEqual(normal['override_rc:arbitrary-dependency.service'], '1')
            config.write_text(config.read_text() + "$nrconf{override_rc}->{qr(rare-new-dependency)}=1;\n1;\n")
            self.assertEqual(policy.needrestart_probe(True)['override_rc:ALL'], '1')
            # Simulate a later fragment undoing the policy: effective probe sees it.
            config.write_text(config.read_text() + "$nrconf{restart}='a';\n1;\n")
            self.assertEqual(policy.needrestart_probe(True)['restart'], 'a')

    def test_real_posix_lock_is_detected_without_opening_dpkg_files(self):
        lock = self.root / 'lock'
        lock.write_text('')
        metadata = lock.stat()
        # Only the file identity is substituted. /proc/locks is the real kernel view.
        original = Path.stat
        def meta(path, *args, **kwargs):
            return metadata if str(path).startswith('/var/lib/dpkg/lock') else original(path, *args, **kwargs)
        child = subprocess.Popen([sys.executable, '-c',
            'import fcntl,sys,time; f=open(sys.argv[1],"r+");fcntl.lockf(f,fcntl.LOCK_EX);print("ready",flush=True);time.sleep(20)', str(lock)], stdout=subprocess.PIPE, text=True)
        try:
            self.assertEqual(child.stdout.readline().strip(), 'ready')
            with patch.object(Path, 'stat', meta), self.assertRaisesRegex(ValueError, 'dpkg lock'):
                policy.maintenance_idle()
        finally:
            child.terminate(); child.wait(timeout=5); child.stdout.close()

    def test_inflight_needrestart_is_rejected_even_without_dpkg_lock(self):
        original = Path.read_text
        def read(path, *args, **kwargs):
            return '' if str(path) == '/proc/locks' else original(path, *args, **kwargs)
        with patch.object(Path, 'read_text', read), patch.object(policy, 'checked', return_value='123 /usr/bin/perl /usr/sbin/needrestart --secret=private'), \
             patch.object(policy, 'inspect_package_process', return_value=('needrestart', ['--secret=private'])), \
             self.assertRaisesRegex(ValueError, r'Maintenance already running: needrestart \(PID 123; action UNKNOWN\)$'):
            policy.maintenance_idle()

    def test_denied_daily_condition_does_not_stop_collectors_but_real_maintenance_does(self):
        original = Path.read_text
        def read(path, *args, **kwargs):
            return '' if str(path) == '/proc/locks' else original(path, *args, **kwargs)
        condition = '{ argv[]=' + policy.HELPER + ' allow ; ignore_errors=no ; }'
        for service in ('apt-daily.service', 'apt-daily-upgrade.service'):
            other = 'apt-daily-upgrade.service' if service == 'apt-daily.service' else 'apt-daily.service'
            for state, substate, gate, allow, process, rejected in (
                ('inactive', 'dead', condition, True, '', False),
                ('activating', 'condition', condition, False, '', False),
                ('activating', 'condition', condition, True, '', True),
                ('activating', 'condition', '', False, '', True),
                ('activating', 'condition', condition, False, '123 /usr/bin/apt-get update', True),
                ('activating', 'start', condition, False, '', True),
                ('active', 'running', condition, False, '', True),
            ):
                output = f'Id={service}\nActiveState={state}\nSubState={substate}\nExecCondition={gate}\n\nId={other}\nActiveState=inactive\nSubState=dead'
                with self.subTest(service=service, state=state, substate=substate, gate=gate, allow=allow, process=process), patch.object(
                    Path, 'read_text', read
                ), patch.object(policy, 'checked', side_effect=lambda c: process if c[0].endswith('/ps') else output), patch.object(
                    policy, 'evaluate', return_value={'allow_maintenance': allow}
                ), patch.object(policy, 'inspect_package_process', return_value=('apt-get', ['update'])):
                    if rejected:
                        with self.assertRaises(ValueError): policy.maintenance_idle()
                    else:
                        policy.maintenance_idle()

    def test_emergency_creation_is_root_only_bounded_and_boot_scoped(self):
        if os.geteuid() != 0:
            self.skipTest('Root-only emergency fixture')
        target = self.root / 'run' / 'emergency.json'
        value = policy.create_override(1, 'approved fixture', True, target)
        self.assertEqual(target.stat().st_mode & 0o777, 0o600)
        self.assertTrue(policy.emergency_valid(value, value['boot_id'], value['issued_monotonic']))
        self.assertFalse(policy.emergency_valid(value, 'another-boot', value['issued_monotonic']))
        self.assertFalse(policy.emergency_valid(value, value['boot_id'], value['expires_monotonic']))
        for minutes in (0, 61):
            with self.assertRaises(ValueError): policy.create_override(minutes, 'fixture', True, target)


@unittest.skipUnless(os.geteuid() == 0, 'Root-only temporary setup fixtures')
class SetupTests(Fixture):
    def setUp(self):
        super().setUp()
        self.files = {str(self.root / str(index)): source for index, source in enumerate(setup.FILES.values())}
        self.config = Path(list(self.files)[1])
        self.backup = self.root / 'manifest.json'
        for target, key, value in (
            (setup, 'FILES', self.files), (setup.policy, 'HELPER', next(iter(self.files))),
            (setup.policy, 'CONFIG', self.config), (setup.policy, 'OVERRIDE', self.root / 'override.json'),
            (setup.policy, 'query_units', lambda _: []), (setup.policy, 'trusted', lambda p: None)):
            mocked = patch.object(target, key, value); mocked.start(); self.addCleanup(mocked.stop)

    def test_setup_manifest_and_rollback_restore_original_content_modes_and_absence(self):
        original = Path(list(self.files)[2]); original.write_bytes(b'original APT config'); original.chmod(0o640)
        setup.install(self.backup, 3600, ['isolated-campaign.service'])
        saved = json.loads(self.backup.read_text())
        self.assertEqual(len(saved['files']), len(setup.FILES))
        config = json.loads(self.config.read_text())
        self.assertEqual(config['query_failure_defer_until_unix'] - config['installed_at_unix'], 3600)
        self.assertIn('isolated-campaign.service', config['acquisition_units'])
        with self.assertRaisesRegex(ValueError, 'Backup already exists'): setup.install(self.backup, 3600, [])
        setup.rollback(self.backup)
        self.assertEqual(original.read_bytes(), b'original APT config')
        self.assertEqual(original.stat().st_mode & 0o777, 0o640)
        self.assertFalse(any(Path(p).exists() for p in self.files if p != str(original)))

    def test_interrupted_setup_and_partial_atomic_write_recover_from_durable_manifest(self):
        original_atomic = setup.atomic
        calls = []
        def crash(path, data, mode, *args):
            calls.append(path)
            if path == self.config:
                path.with_name(path.name + '.installing').write_bytes(data[:7])
                raise OSError('simulated setup crash')
            original_atomic(path, data, mode, *args)
        with patch.object(setup, 'atomic', side_effect=crash), self.assertRaisesRegex(OSError, 'setup crash'):
            setup.install(self.backup, 100, [])
        self.assertEqual(calls[0], self.backup)
        self.assertTrue(Path(next(iter(self.files))).exists())
        setup.rollback(self.backup)
        self.assertFalse(any(Path(p).exists() for p in self.files))
        self.assertFalse(self.config.with_name(self.config.name + '.installing').exists())

    def test_rollback_rejects_drift_before_restoring_any_file(self):
        setup.install(self.backup, 100, [])
        self.config.write_text('later operator change')
        before = {p: Path(p).read_bytes() for p in self.files}
        with self.assertRaisesRegex(ValueError, 'File changed'): setup.rollback(self.backup)
        self.assertEqual(before, {p: Path(p).read_bytes() for p in self.files})

    def test_active_mce_prevents_setup_and_fallback_cannot_be_unbounded(self):
        with patch.object(setup.policy, 'query_units', return_value=[unit()]), self.assertRaisesRegex(ValueError, 'Acquisition active'):
            setup.install(self.backup, 100, [])
        for duration in (0, policy.MAX_WINDOW + 1):
            with self.assertRaises(ValueError): setup.install(self.backup, duration, [])
        self.assertFalse(self.backup.exists())


class PredicateFixture(Fixture):
    def predicate(self):
        self.fixture = self.root / 'decision.json'
        helper = self.root / 'predicate'
        helper.write_text('#!/usr/bin/python3\n' +
            'import importlib.machinery,importlib.util,json,sys\n' +
            f'l=importlib.machinery.SourceFileLoader("p",{str(SOURCE)!r});s=importlib.util.spec_from_loader(l.name,l);p=importlib.util.module_from_spec(s);l.exec_module(p)\n' +
            f'p.evaluate=lambda:p.decide(**json.load(open({str(self.fixture)!r})))\n' +
            'sys.exit(p.main())\n')
        helper.chmod(0o755)
        return helper

    def decide(self, *, expired=False, failed=False, override=None):
        self.fixture.write_text(json.dumps(dict(config={}, units=[unit(state='failed' if failed else 'active', limit='100s')],
            override=override, boot='boot-a', monotonic=200 if expired else 199, wall=1000000)))


class AptTests(PredicateFixture):
    def test_actual_apt_gate_rejects_before_fake_dpkg_and_releases_at_expiry_and_emergency(self):
        helper = self.predicate()
        package = self.root / 'package'; (package / 'DEBIAN').mkdir(parents=True)
        (package / 'DEBIAN/control').write_text('Package: maintenance-test-empty\nVersion: 1\nArchitecture: all\nMaintainer: Fixture <fixture@example.invalid>\nDescription: empty isolated fixture\n')
        deb = self.root / 'fixture.deb'
        subprocess.run(['/usr/bin/dpkg-deb', '--build', str(package), str(deb)], check=True, capture_output=True)
        marker = self.root / 'fake-dpkg-called'
        fake = self.root / 'dpkg'
        fake.write_text('#!/usr/bin/python3\nimport pathlib,sys\na=sys.argv[1:]\n'
            'if "--version" in a:print("Debian dpkg package management program version 1.22.6 (amd64).");sys.exit(0)\n'
            'if "--print-architecture" in a:print("amd64");sys.exit(0)\n'
            'if not set(a)&{"--unpack","--configure","--remove","--purge","--triggers-only"}:sys.exit(0)\n' +
            f'pathlib.Path({str(marker)!r}).write_text(repr(a));sys.exit(73)\n')
        fake.chmod(0o755)
        for name in ('state/lists/partial', 'cache/archives/partial', 'parts', 'log'):
            (self.root / name).mkdir(parents=True, exist_ok=True)
        (self.root / 'cache/archives/maintenance-test-empty_1_all.deb').write_bytes(deb.read_bytes())
        status = self.root / 'status'; status.write_text('')
        config = self.root / 'apt.conf'
        config.write_text(f'Dir::Etc::main "/dev/null";\nDir::Etc::parts "{self.root}/parts";\n'
            f'Dir::Etc::sourcelist "/dev/null";\nDir::Etc::sourceparts "{self.root}/parts";\n'
            f'Dir::State "{self.root}/state";\nDir::State::status "{status}";\n'
            f'Dir::Cache "{self.root}/cache";\nDir::Log "{self.root}/log";\n'
            f'Dir::Bin::dpkg "{fake}";\nAPT::Sandbox::User "root";\n' +
            SOURCE.with_name('90-acquisition-maintenance.apt.conf').read_text().replace(policy.HELPER, str(helper)))
        env = {**os.environ, 'APT_CONFIG': str(config)}
        dump = subprocess.check_output(['/usr/bin/apt-config', 'dump'], env=env, text=True)
        self.assertNotIn('Post-Invoke', dump)
        self.assertIn(str(helper) + ' allow', dump)
        override = dict(issued_monotonic=190, expires_monotonic=250, boot_id='boot-a', reason='fixture', acknowledge_interruption=True)
        for mode in ('protected', 'expired', 'failed', 'emergency', 'reboot'):
            self.decide(expired=mode == 'expired', failed=mode == 'failed',
                        override=({**override, 'boot_id': 'old-boot'} if mode == 'reboot' else override) if mode in ('emergency', 'reboot') else None)
            marker.unlink(missing_ok=True)
            result = subprocess.run(['/usr/bin/apt-get', '-y', '--no-download', 'install', str(deb)], env=env, text=True, capture_output=True)
            self.assertNotEqual(result.returncode, 0)  # fake dpkg always refuses installation
            if mode in ('protected', 'reboot'):
                self.assertFalse(marker.exists(), result.stdout + result.stderr)
                self.assertIn('ACQUISITION_PROTECTED', result.stderr)
            else:
                self.assertTrue(marker.exists(), result.stdout + result.stderr)


@unittest.skipUnless(os.geteuid() == 0 and os.environ.get('MAINTENANCE_SYSTEMD_TEST') == '1', 'Opt-in root synthetic systemd fixtures')
class SystemdTests(PredicateFixture):
    def test_actual_exec_condition_skips_during_hold_and_releases_at_expiry(self):
        helper = self.predicate()
        for expired in (False, True):
            self.decide(expired=expired)
            name = 'maintenance-test-' + uuid.uuid4().hex + '.service'
            marker = self.root / name
            try:
                result = subprocess.run(['systemd-run', '--quiet', '--wait', '--unit=' + name, '-p', 'Type=oneshot',
                                        '-p', 'ExecCondition=' + str(helper) + ' allow', '/usr/bin/touch', str(marker)], capture_output=True, text=True, timeout=10)
                self.assertEqual(marker.exists(), expired)
                state = subprocess.check_output(['systemctl', 'show', name, '-p', 'ActiveState', '-p', 'Result'], text=True)
                self.assertIn('ActiveState=inactive', state, result.stderr)
                self.assertTrue('Result=success' in state or 'Result=exec-condition' in state, state)
                if expired:
                    self.assertEqual(result.returncode, 0, result.stderr)
            finally:
                subprocess.run(['systemctl', 'stop', name], capture_output=True, timeout=5)
                subprocess.run(['systemctl', 'reset-failed', name], capture_output=True, timeout=5)

    def test_unexpected_dependency_restart_ends_owner_without_restart_or_recertification(self):
        prefix = 'maintenance-test-' + uuid.uuid4().hex
        dependency, owner = prefix + '-dependency.service', prefix + '-owner.service'
        evidence = self.root / 'owner'; evidence.mkdir()
        historical = self.root / 'historical-UNCERTIFIED.json'; historical.write_text('{"status":"UNCERTIFIED"}')
        before = historical.read_bytes()
        # Model the existing fresh-run/one-shot claim before invoking the real supervisor.
        claim = self.root / 'claim.py'
        claim.write_text(f'open({str(evidence / "STARTED-ONCE")!r}, "x").close()\n')
        try:
            subprocess.run(['systemd-run', '--quiet', '--unit=' + dependency, '-p', 'Type=exec', '/usr/bin/sleep', '30'], check=True)
            subprocess.run(['systemd-run', '--quiet', '--unit=' + owner, '-p', 'Type=exec', '-p', 'KillMode=mixed',
                            '-p', 'Restart=no', '-p', 'BindsTo=' + dependency, '-p', 'After=' + dependency,
                            '-p', 'ExecStartPre=' + sys.executable + ' ' + str(claim),
                            '-p', 'Environment=PYTHONPATH=' + os.environ.get('PYTHONPATH', ''),
                            sys.executable, '-B', str(REPO / 'runtime/scripts/test_linux_collector.py'),
                            '--owner-fixture', str(evidence), 'graceful'], check=True)
            wait_for(lambda: (evidence / 'ready.json').exists())
            subprocess.run(['systemctl', 'restart', dependency], check=True, timeout=5)
            wait_for(lambda: (evidence / 'result.json').exists())
            receipt = json.loads((evidence / 'result.json').read_text())
            self.assertEqual(receipt['exit_code'], 143)
            self.assertFalse(receipt['forced'])
            self.assertEqual(historical.read_bytes(), before)
            self.assertFalse(list(evidence.glob('*certificate*')))
            wait_for(lambda: 'MainPID=0' in subprocess.check_output(['systemctl', 'show', owner, '-p', 'MainPID'], text=True))
            state = subprocess.check_output(['systemctl', 'show', owner, '-p', 'MainPID', '-p', 'NRestarts'], text=True)
            self.assertEqual(set(state.splitlines()), {'MainPID=0', 'NRestarts=0'})
        finally:
            subprocess.run(['systemctl', 'stop', owner, dependency], capture_output=True, timeout=5)
            subprocess.run(['systemctl', 'reset-failed', owner, dependency], capture_output=True, timeout=5)


if __name__ == '__main__':
    unittest.main()

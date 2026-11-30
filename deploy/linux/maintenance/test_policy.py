"""Focused admission tests; no production updates, clocks, or services are changed."""
import importlib.machinery
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

SOURCE = Path(__file__).with_name('acquisition-maintenance-policy')
loader = importlib.machinery.SourceFileLoader('maintenance_policy', str(SOURCE))
spec = importlib.util.spec_from_loader(loader.name, loader)
policy = importlib.util.module_from_spec(spec)
loader.exec_module(policy)


def unit(name='mce-duration@test.service', state='active', start=100, limit='1d 1min'):
    return {'Id': name, 'ActiveState': state, 'ActiveEnterTimestampMonotonic': str(start * 1000000),
            'InactiveExitTimestampMonotonic': str(start * 1000000), 'RuntimeMaxUSec': limit, 'Restart': 'no'}


class AdmissionTests(unittest.TestCase):
    def decision(self, units, override=None, mono=200):
        return policy.decide({}, units, override, 'boot-a', mono, 1000000)

    def test_current_mce_protected_while_factory_failed(self):
        d = self.decision([unit('microstructure-collector.service', 'failed'), unit()])
        self.assertFalse(d['allow_maintenance'])
        self.assertEqual([w['unit'] for w in d['windows']], ['mce-duration@test.service'])

    def test_factory_and_shared_guard_protected(self):
        self.assertFalse(self.decision([unit('microstructure-collector.service')])['allow_maintenance'])
        self.assertFalse(self.decision([unit('mce-duration-guard@test.service')])['allow_maintenance'])

    def test_stopped_and_failed_do_not_hold_updates(self):
        self.assertTrue(self.decision([unit(state='inactive'), unit(state='failed')])['allow_maintenance'])

    def test_activating_uses_start_transition_not_previous_activation(self):
        u = unit(state='activating', start=1)
        u['InactiveExitTimestampMonotonic'] = '199000000'
        self.assertEqual(self.decision([u])['windows'][0]['deadline_monotonic'], 86659)

    def test_expired_active_service_cannot_disable_updates_indefinitely(self):
        d = self.decision([unit(limit='1min')])
        self.assertTrue(d['allow_maintenance'])
        self.assertEqual(d['expired_active_units'], ['mce-duration@test.service'])

    def test_expiration_boundary(self):
        self.assertFalse(self.decision([unit(limit='100s')], mono=199)['allow_maintenance'])
        self.assertTrue(self.decision([unit(limit='100s')], mono=200)['allow_maintenance'])

    def test_infinite_runtime_has_eight_day_ceiling(self):
        self.assertTrue(self.decision([unit(limit='infinity')], mono=100 + policy.MAX_WINDOW)['allow_maintenance'])
        self.assertEqual(policy.seconds('100w'), policy.MAX_WINDOW)

    def test_multiple_independent_deadlines(self):
        d = self.decision([unit('microstructure-collector.service', limit='1min'), unit()])
        self.assertFalse(d['allow_maintenance'])
        self.assertEqual(len(d['windows']), 1)

    def test_runtime_parser(self):
        self.assertEqual(policy.seconds('1w 1h 2min 30s'), 608550)
        self.assertEqual(policy.seconds('1500ms'), 1.5)
        for value in ['NaN', '-1s', '0', '5 bananas']:
            with self.assertRaises(ValueError): policy.seconds(value)

    def test_invalid_activation_is_not_assumed_safe(self):
        for start in [0, 201]:
            with self.assertRaises(ValueError): self.decision([unit(start=start)])

    def test_emergency_is_bounded_boot_scoped_and_acknowledged(self):
        override = {'issued_monotonic': 190, 'expires_monotonic': 250, 'boot_id': 'boot-a',
                    'reason': 'Emergency security maintenance', 'acknowledge_interruption': True}
        self.assertTrue(self.decision([unit()], override)['allow_maintenance'])
        for patch in [{'expires_monotonic': 190}, {'expires_monotonic': 10000},
                      {'boot_id': 'new-boot'}, {'acknowledge_interruption': False}, {'reason': ''}]:
            self.assertFalse(self.decision([unit()], {**override, **patch})['allow_maintenance'])
        self.assertFalse(self.decision([unit()], override, mono=250)['allow_maintenance'])

    def test_query_failure_is_fail_closed_until_fixed_expiry_then_releases(self):
        c = {'installed_at_unix': 100, 'query_failure_defer_until_unix': 1000}
        self.assertFalse(policy.bounded_failure(c, 'DBus unavailable', 999)['allow_maintenance'])
        self.assertTrue(policy.bounded_failure(c, 'DBus unavailable', 1000)['allow_maintenance'])
        with self.assertRaises(ValueError):
            policy.bounded_failure({**c, 'query_failure_defer_until_unix': 10000000}, 'error', 999)

    def test_parse_systemd_output(self):
        text = '\n\n'.join('\n'.join(k + '=' + v for k, v in u.items()) for u in [unit(), unit(state='failed')])
        self.assertEqual(len(policy.parse_units(text)), 2)
        with self.assertRaises(ValueError): policy.parse_units('')
        with self.assertRaises(ValueError): policy.parse_units('Id=test.service')

    @unittest.skipUnless(sys.platform == 'linux', 'Ubuntu Perl configuration')
    def test_needrestart_config_defers_every_service_and_container_only_during_hold(self):
        source = SOURCE.with_name('90-acquisition-maintenance.conf').read_text()
        # Evaluate the actual Perl fragment with a harmless predicate fixture.
        for protected in [False, True]:
            with tempfile.TemporaryDirectory() as tmp:
                stub = Path(tmp) / 'predicate'
                stub.write_text('#!/bin/sh\nexit ' + ('1' if protected else '0') + '\n')
                stub.chmod(0o755)
                config = Path(tmp) / 'needrestart.conf'
                config.write_text(source.replace('/usr/local/libexec/acquisition-maintenance-policy', str(stub)))
                probe = r'''our %nrconf = (restart=>'a',defno=>0,override_rc=>{},override_cont=>{});
do $ARGV[0]; die $@ if $@;
for my $svc ('microstructure-campaign.service','mce-duration@test.service',
 'systemd-networkd.service','systemd-manager','dbus.service','chrony.service') {
 my $restart=!$nrconf{defno};
 for my $re (keys %{$nrconf{override_rc}}) { if($svc =~ /$re/) {$restart=$nrconf{override_rc}->{$re};last;} }
 print "$svc=".($restart?1:0)."\n";
}
print "mode=$nrconf{restart}\n";
my $cont=1; for my $re(keys %{$nrconf{override_cont}}) {if('test-container' =~ /$re/){$cont=$nrconf{override_cont}->{$re};last;}}
print "container=$cont\n";
'''
                result = subprocess.run(['/usr/bin/perl', '-e', probe, str(config)],
                                        capture_output=True, text=True, check=True)
                values = dict(line.split('=', 1) for line in result.stdout.splitlines())
                self.assertEqual(values.pop('mode'), 'l' if protected else 'a')
                self.assertEqual(set(values.values()), {'0'} if protected else {'1'})


class PreflightTests(unittest.TestCase):
    def setUp(self):
        self.config = dict(version=1, installed_at_unix=900, query_failure_defer_until_unix=100000,
                           acquisition_units=policy.REQUIRED_UNITS.copy())
        self.units = [unit('microstructure-collector.service', limit='4min'), unit()]
        self.apt = ('DPkg::Pre-Invoke:: "' + policy.HELPER + ' allow";\n'
                    'APT::Periodic::Update-Package-Lists "1";\nAPT::Periodic::Unattended-Upgrade "1";')
        self.condition = '{ path=' + policy.HELPER + ' ; argv[]=' + policy.HELPER + ' allow ; ignore_errors=no ; }'
        self.held = {'restart': 'l', 'defno': '1', 'override_rc:test': '0', 'override_cont:test': '0'}
        self.normal = {'restart': 'a', 'defno': '0', 'override_rc:test': '1', 'override_cont:test': '1'}
        for target, values in ((policy, {'trusted': lambda p: None, 'secure_read': lambda p: self.config,
                                       'query_units': lambda p: self.units, 'checked': self.external,
                                       'maintenance_idle': lambda: None, 'needrestart_probe': self.perl}),
                               (policy.time, {'monotonic': lambda: 200, 'time': lambda: 1000}), (Path, {'exists': lambda: False})):
            for key, value in values.items():
                mock = patch.object(target, key, side_effect=value)
                mock.start(); self.addCleanup(mock.stop)

    def external(self, command):
        if command[0].endswith('apt-config'):
            return self.apt
        if 'ExecCondition' in command:
            return self.condition
        return 'UnitFileState=enabled\nActiveState=active'

    def perl(self, protected):
        return dict(self.held if protected else self.normal)

    def admit(self, active=True):
        return policy.preflight('microstructure-collector.service', 50, active)

    def test_active_protected_window_records_effective_policy_and_finite_release(self):
        self.apt += '\nAcquire::http::Proxy "http://user:secret@proxy";'
        report = self.admit()
        self.assertEqual(report['result'], 'PASS')
        self.assertFalse(report['policy']['allow_maintenance'])
        self.assertEqual(report['runtime_limit_seconds'], 240)
        self.assertIn('NEXT_NORMAL_ATTEMPT', report['restoration'])
        self.assertNotIn('secret', json.dumps(report))

    def test_interrupted_install_rejects_each_missing_component(self):
        paths = []
        with patch.object(policy, 'trusted', side_effect=paths.append):
            self.admit()
        for missing in paths:
            def check(path):
                if path == missing:
                    raise FileNotFoundError('missing maintenance component: ' + str(path))
            with self.subTest(path=missing), patch.object(policy, 'trusted', side_effect=check), self.assertRaises(FileNotFoundError):
                self.admit()

    def test_missing_or_disabled_automatic_installation_and_checks_fail_closed(self):
        for apt in ('', self.apt.replace(' allow', ' status'), self.apt.replace('"1"', '"0"'),
                    self.apt + '\nAPT::Periodic::Enable "0";',
                    self.apt + '\nUnattended-Upgrade::Automatic-Reboot "true";',
                    self.apt + '\nUnattended-Upgrade::InstallOnShutdown "true";'):
            with self.subTest(apt=apt):
                before, self.apt = self.apt, apt
                with self.assertRaises(ValueError): self.admit()
                self.apt = before

    def test_missing_or_ignored_effective_exec_condition_is_rejected(self):
        for condition in ('', self.condition.replace('ignore_errors=no', 'ignore_errors=yes')):
            self.condition = condition
            with self.assertRaisesRegex(ValueError, 'ExecCondition'): self.admit()

    def test_each_daily_service_requires_its_own_effective_gate(self):
        original = self.external
        for service in ('apt-daily.service', 'apt-daily-upgrade.service'):
            for condition in ('', self.condition.replace('ignore_errors=no', 'ignore_errors=yes')):
                with self.subTest(service=service, condition=condition), patch.object(
                    policy, 'checked', side_effect=lambda c: condition if service in c and 'ExecCondition' in c else original(c)
                ), self.assertRaisesRegex(ValueError, service + ' ExecCondition'):
                    self.admit()

    def test_masked_inactive_or_disabled_timers_prevent_permanent_hold(self):
        for props in ('UnitFileState=masked\nActiveState=active', 'UnitFileState=enabled\nActiveState=inactive'):
            original = self.external
            with patch.object(policy, 'checked', side_effect=lambda c: props if c[-1] == 'ActiveState' else original(c)), \
                 self.assertRaisesRegex(ValueError, 'timer'):
                self.admit()

    def test_effective_needrestart_dependency_escape_or_permanent_disable_rejected(self):
        for values in ({**self.held, 'restart': 'a'}, {**self.held, 'override_rc:dbus': '1'},
                       {**self.held, 'override_cont:container': '1'}):
            self.held = values
            with self.assertRaisesRegex(ValueError, 'needrestart'): self.admit()
        self.held = {'restart': 'l', 'defno': '1', 'override_rc:test': '0'}
        self.normal['restart'] = 'l'
        with self.assertRaisesRegex(ValueError, 'restore normal'): self.admit()

    def test_mce_guard_review_and_own_unit_must_be_enrolled(self):
        for missing in policy.REQUIRED_UNITS:
            self.config['acquisition_units'] = [u for u in policy.REQUIRED_UNITS if u != missing]
            with self.assertRaisesRegex(ValueError, 'Factory/MCE'): self.admit()
        self.config['acquisition_units'] = policy.REQUIRED_UNITS.copy()
        with self.assertRaisesRegex(ValueError, 'not enrolled'):
            policy.preflight('new-campaign.service', 50)

    def test_expired_infinite_short_and_oversized_windows_rejected(self):
        for limit in ('infinity', '10w', '1min', '120s'):
            self.units[0]['RuntimeMaxUSec'] = limit
            with self.subTest(limit=limit), self.assertRaises(ValueError): self.admit()

    def test_crash_releases_maintenance_but_cannot_silently_readmit_inactive_owner(self):
        self.units = [unit('microstructure-collector.service', state='failed', limit='4min'), unit(state='failed')]
        self.assertTrue(self.admit(active=False)['policy']['allow_maintenance'])
        with self.assertRaisesRegex(ValueError, 'no active'): self.admit()

    def test_reboot_uses_new_unit_activation_and_rejects_stale_timestamp(self):
        self.units[0]['ActiveEnterTimestampMonotonic'] = '500000000'
        with self.assertRaisesRegex(ValueError, 'activation timestamp'): self.admit()
        self.units[0]['ActiveEnterTimestampMonotonic'] = '190000000'
        self.assertEqual(self.admit()['policy']['windows'][0]['deadline_monotonic'], 430)

    def test_emergency_always_blocks_new_acquisition_until_revoked(self):
        with patch.object(Path, 'exists', return_value=True), self.assertRaisesRegex(ValueError, 'Emergency'):
            self.admit()

    def test_query_failure_is_never_an_acquisition_admission_fallback(self):
        with patch.object(policy, 'query_units', side_effect=OSError('systemd unavailable')), self.assertRaises(OSError):
            self.admit()

    def test_already_running_maintenance_rejected(self):
        with patch.object(policy, 'maintenance_idle', side_effect=ValueError('dpkg lock held')), \
             self.assertRaisesRegex(ValueError, 'dpkg lock'): self.admit()

    def test_auto_restart_cannot_renew_any_coexisting_window(self):
        for index in (0, 1):
            self.units[index]['Restart'] = 'always'
            with self.assertRaisesRegex(ValueError, 'automatic restart'): self.admit()
            self.units[index]['Restart'] = 'no'

    def test_fixed_fallback_must_cover_acquisition_and_never_renews_itself(self):
        self.config['query_failure_defer_until_unix'] = 1049
        with self.assertRaisesRegex(ValueError, 'expires before acquisition'): self.admit()
        self.assertEqual(self.config['query_failure_defer_until_unix'], 1049)


if __name__ == '__main__':
    unittest.main(verbosity=2)

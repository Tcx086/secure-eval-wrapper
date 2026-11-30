"""Regression coverage for harmless package queries and actual maintenance."""
from pathlib import Path
import unittest
from unittest.mock import patch
from test_policy import policy


class PackageQueries(unittest.TestCase):
    def test_exact_queries_do_not_interrupt_acquisition(self):
        queries = [
            ['--print-architecture'], ['--print-foreign-architectures'], ['--version'], ['--help'],
            ['--compare-versions', '1:2.3-4', 'lt', '2:3.4~rc1'],
            ['--compare-versions', '', 'lt-nl', '1'],
            ['-l'], ['-l', 'wget'], ['--status', 'python3'], ['-s', 'libc6:amd64'],
            ['-L', 'dpkg'], ['--search', '/usr/bin/dpkg'], ['-W', 'lib*'], ['--get-selections'],
        ]
        for args in queries:
            with self.subTest(args=args):
                self.assertTrue(policy.read_only_package_query('dpkg', args))
                with patch.object(policy, 'checked', return_value='123 /usr/bin/dpkg ' + ' '.join(args)), patch.object(
                    policy, 'inspect_package_process', return_value=('dpkg', args)
                ):
                    policy.reject_package_processes()

    def test_mutations_unknown_actions_and_configurable_simulations_remain_blocked(self):
        cases = [
            ('dpkg', []), ('dpkg', ['-i', 'package.deb']), ('dpkg', ['--configure', '-a']),
            ('dpkg', ['--remove', 'wget']), ('dpkg', ['--purge', 'wget']),
            ('dpkg', ['--add-architecture', 'arm64']), ('dpkg', ['--set-selections']),
            ('dpkg', ['--help', '--configure', '-a']), ('dpkg', ['--list', '--root=/tmp/foreign']),
            ('dpkg', ['--status', '--pre-invoke=SECRET']), ('dpkg', ['--status', '@args']),
            ('dpkg', ['--compare-versions', '1', 'eq', '1', '--configure', '-a']),
            ('dpkg', ['--compare-versions', '--root=/tmp', 'eq', '1']),
            ('dpkg', ['--future-operation']), ('dpkg', ['--print-architecture --configure -a']),
            ('apt-get', ['-s', 'install', 'wget']), ('apt-get', ['-o', 'APT::Update::Pre-Invoke=SECRET', 'update']),
            ('apt-get', ['update']), ('apt', ['upgrade']), ('needrestart', ['-r', 'l']),
            ('unattended-upgrade', ['--dry-run']), ('dpkg', ['--log=/tmp/file', '--version']),
        ]
        for name, args in cases:
            with self.subTest(name=name, args=args):
                self.assertFalse(policy.read_only_package_query(name, args))
                with patch.object(policy, 'checked', return_value='123 /usr/bin/' + name), patch.object(
                    policy, 'inspect_package_process', return_value=(name, args)
                ), self.assertRaises(ValueError) as error:
                    policy.reject_package_processes()
                self.assertNotIn('SECRET', str(error.exception))

    def test_procfs_boundaries_override_misleading_ps_display(self):
        data = b'/usr/bin/dpkg\0--print-architecture --configure -a\0'
        with patch.object(Path, 'read_bytes', return_value=data):
            found = policy.inspect_package_process(123)
        self.assertEqual(found, ('dpkg', ['--print-architecture --configure -a']))
        self.assertFalse(policy.read_only_package_query(*found))
        self.assertIsNone(policy.package_command(['echo', 'dpkg', '--configure', '-a']))
        self.assertIsNone(policy.package_command(['sh', '-c', 'dpkg --configure -a']))
        self.assertEqual(policy.package_command(['/usr/bin/perl', '/usr/sbin/needrestart', '-r', 'a']),
                         ('needrestart', ['-r', 'a']))

    def test_disappeared_candidate_is_not_a_running_transaction(self):
        with patch.object(Path, 'read_bytes', side_effect=FileNotFoundError):
            self.assertIsNone(policy.inspect_package_process(123))
        with patch.object(policy, 'checked', return_value='123 /usr/bin/dpkg --version'), patch.object(
            policy, 'inspect_package_process', return_value=None
        ):
            policy.reject_package_processes()

    def test_unreadable_live_candidate_still_fails_closed(self):
        with patch.object(Path, 'read_bytes', side_effect=PermissionError), self.assertRaisesRegex(ValueError, 'Cannot inspect'):
            policy.inspect_package_process(123)
        with patch.object(Path, 'read_bytes', return_value=b''), patch.object(
            Path, 'read_text', return_value='123 (dpkg) R 1 0'
        ), self.assertRaisesRegex(ValueError, 'unavailable'):
            policy.inspect_package_process(123)
        with patch.object(Path, 'read_bytes', return_value=b''), patch.object(
            Path, 'read_text', return_value='123 (dpkg) Z 1 0'
        ):
            self.assertIsNone(policy.inspect_package_process(123))


if __name__ == '__main__':
    unittest.main()

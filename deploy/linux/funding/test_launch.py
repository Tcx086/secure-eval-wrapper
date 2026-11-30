import importlib.util
import json
from pathlib import Path
import tempfile
import types
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('funding_launch', Path(__file__).with_name('launch.py'))
launch = importlib.util.module_from_spec(spec)
spec.loader.exec_module(launch)


class FundingAdmissionTests(unittest.TestCase):
    def setUp(self):
        self.config = dict(version=1, duration_seconds=1800, root='/srv/microstructure/hot/supplementary-funding-v1/published',
                           hot_uuid='fixture-uuid', minimum_free_bytes=53687091200,
                           historical_enabled=False, liquidation_enabled=False)
        self.mount = dict(target='/srv/microstructure/hot', uuid='fixture-uuid', fstype='ext4', options='rw,relatime')
        self.patches = [patch.object(launch.pwd, 'getpwnam', return_value=types.SimpleNamespace(pw_uid=123, pw_gid=456)),
                        patch.object(launch.grp, 'getgrnam', return_value=types.SimpleNamespace(gr_gid=789)),
                        patch.object(Path, 'stat', return_value=types.SimpleNamespace(st_uid=123, st_gid=789, st_mode=0o2750)),
                        patch.object(Path, 'is_symlink', return_value=False),
                        patch.object(Path, 'resolve', lambda p: p),
                        patch.object(launch.os, 'statvfs', return_value=types.SimpleNamespace(f_bavail=100000000, f_frsize=4096))]
        for item in self.patches:
            item.start()
            self.addCleanup(item.stop)

    def check(self):
        return launch.validate(self.config, self.mount, uid=123, gid=456)

    def test_admitted_finite_profile(self):
        self.assertEqual(str(self.check()), self.config['root'])

    def test_wrong_disk_or_readonly_is_rejected(self):
        for key, value in [('uuid', 'other'), ('fstype', 'xfs'), ('options', 'ro'), ('target', '/')]:
            with self.subTest(key=key):
                original = self.mount[key]; self.mount[key] = value
                with self.assertRaises(ValueError): self.check()
                self.mount[key] = original

    def test_no_os_fallback_or_unbounded_duration_or_backfill(self):
        for key, value in [('root', '/tmp/funding'), ('duration_seconds', 0), ('duration_seconds', 86400),
                           ('historical_enabled', True), ('liquidation_enabled', True), ('minimum_free_bytes', 1)]:
            with self.subTest(key=key):
                original = self.config[key]; self.config[key] = value
                with self.assertRaises(ValueError): self.check()
                self.config[key] = original

    def test_research_write_permission_is_rejected(self):
        with patch.object(Path, 'stat', return_value=types.SimpleNamespace(st_uid=123, st_gid=789, st_mode=0o2770)):
            with self.assertRaises(ValueError): self.check()

    def test_insufficient_space_is_rejected(self):
        with patch.object(launch.os, 'statvfs', return_value=types.SimpleNamespace(f_bavail=1, f_frsize=4096)):
            with self.assertRaises(ValueError): self.check()

    def test_foreign_owner_is_rejected(self):
        for uid,gid in [(0,456),(123,789),(124,456)]:
            with self.assertRaises(ValueError): launch.validate(self.config,self.mount,uid=uid,gid=gid)

    def test_authorization_is_bound_to_boot_config_and_short_expiry(self):
        token = dict(config_sha256='config', boot_id='boot', expires_unix=1100)
        launch.validate_authorization(token, 'config', 'boot', 1000)
        for key,value in [('config_sha256','other'),('boot_id','other'),('expires_unix',999),('expires_unix',4601)]:
            with self.subTest(key=key):
                bad = {**token, key:value}
                with self.assertRaises(ValueError): launch.validate_authorization(bad,'config','boot',1000)

    def test_unit_has_no_automatic_install_or_restart_and_bounds_children(self):
        text = Path(__file__).with_name('microstructure-funding.service').read_text()
        self.assertNotIn('[Install]', text)
        for contract in ['Restart=no', 'RuntimeMaxSec=2100', 'TimeoutStopSec=150', 'KillMode=mixed',
                         'MemoryMax=768M', 'ConditionPathExists=/etc/microstructure/funding-authorized.json']:
            self.assertIn(contract, text)


if __name__ == '__main__':
    unittest.main()

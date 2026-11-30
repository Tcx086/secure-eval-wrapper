"""Synthetic storage faults only; never mounts/unmounts or touches real disks."""
from contextlib import ExitStack
import errno
import io
import json
import os
from pathlib import Path
import signal
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "backtest/discovery/data"))
import linux_storage as storage


class StorageTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.hot = self.root / "hot"
        self.hot.mkdir()
        self.config = json.loads((Path(__file__).resolve().parents[2] / "deploy/linux/collector.example.json").read_text())
        self.config["hot_root"] = str(self.hot)
        for key in storage.ROOT_KEYS:
            root = self.hot / key
            root.mkdir(mode=0o750 if key == "dataset_root" else 0o700)
            self.config[key] = str(root)
        dev = self.hot.stat().st_dev
        stack = self.enterContext(ExitStack())
        if sys.platform != "linux":
            # Simulate POSIX metadata only; physical mounts/fsync remain Linux gates.
            stack.enter_context(patch.dict(sys.modules, {"pwd": SimpleNamespace(getpwnam=None), "grp": SimpleNamespace(getgrnam=None)}))
            stack.enter_context(patch.object(os, "major", return_value=8, create=True))
            stack.enter_context(patch.object(os, "minor", return_value=1, create=True))
            stack.enter_context(patch.object(os, "makedev", side_effect=lambda major, minor: dev if (major, minor) == (8, 1) else dev + 1, create=True))
            stack.enter_context(patch.object(os, "ST_RDONLY", 1, create=True))
        self.mount = dict(id="7", device=f"{os.major(dev)}:{os.minor(dev)}", root="/", target=str(self.hot),
                          options={"rw"}, super_options={"rw"}, fstype="ext4")
        self.capacity = SimpleNamespace(f_flag=0, f_bavail=100*1024**3, f_frsize=1, f_blocks=200*1024**3, f_favail=100)
        self.modes = {self.hot: 0o755, **{Path(self.config[k]): 0o750 if k == "dataset_root" else 0o700 for k in storage.ROOT_KEYS}}
        import pwd, grp
        stack.enter_context(patch.object(pwd, "getpwnam", return_value=SimpleNamespace(pw_uid=1001)))
        stack.enter_context(patch.object(grp, "getgrnam", side_effect=lambda name: SimpleNamespace(gr_gid=1002 if name == self.config["research_group"] else 1001)))
        stack.enter_context(patch.object(os, "geteuid", return_value=1001, create=True))
        stack.enter_context(patch.object(os, "getegid", return_value=1001, create=True))
        self.mount_reader = storage.mount_table
        stack.enter_context(patch.object(storage, "mount_table", side_effect=lambda: [self.mount]))
        stack.enter_context(patch.object(os, "statvfs", return_value=self.capacity, create=True))
        stack.enter_context(patch.object(os, "access", side_effect=lambda p, mode: Path(p) != self.hot))
        exists = Path.exists
        stack.enter_context(patch.object(Path, "exists", lambda p: True if p.as_posix().startswith(("/dev/disk/by-uuid/", "/sys/dev/block/")) else exists(p)))
        original = Path.stat
        def metadata(path, *args, **kwargs):
            if path.as_posix().startswith("/dev/disk/by-uuid/"):
                return SimpleNamespace(st_mode=stat.S_IFBLK, st_rdev=dev)
            if path.as_posix().startswith("/sys/dev/block/"):
                return original(self.root)
            info = original(path, *args, **kwargs)
            if path == self.hot:
                fields = list(info)
                fields[4] = 0
                if sys.platform != "linux": fields[0] = stat.S_IFDIR | self.modes[path]
                return os.stat_result(fields)
            if str(path) in [self.config[key] for key in storage.ROOT_KEYS]:
                fields = list(info)
                fields[4:6] = [1001, 1002 if str(path) == self.config["dataset_root"] else 1001]
                if sys.platform != "linux": fields[0] = stat.S_IFDIR | self.modes[path]
                return os.stat_result(fields)
            return info
        stack.enter_context(patch.object(Path, "stat", metadata))
        storage._last_health = None

    def blocked(self, reason, **kwargs):
        with self.assertRaises(storage.StorageBlocked) as error:
            storage.health(self.config, **kwargs)
        self.assertEqual(error.exception.reason, reason)

    def test_valid_read_only_admission(self):
        before = list(self.hot.rglob("*"))
        report = storage.health(self.config)
        self.assertEqual(report["result"], "PASS")
        self.assertEqual(report["minimum_free_bytes"], 50*1024**3)
        self.assertEqual(before, list(self.hot.rglob("*")))

    def test_missing_mount_and_parent_filesystem_denied(self):
        self.mount["target"] = str(self.root)
        self.blocked("STORAGE_MOUNT_MISSING")
        self.assertEqual(len(list(self.hot.iterdir())), 3)

    def test_mountinfo_parser_decodes_paths_and_superblock_flags(self):
        with patch.object(Path, "read_text", return_value="7 1 8:1 / /srv/hot\\040disk rw,relatime - ext4 /dev/nvme1n1p1 ro,errors=remount-ro\n"):
            rows = self.mount_reader()
        self.assertEqual(rows[0]["target"], "/srv/hot disk")
        self.assertEqual(rows[0]["super_options"], {"ro", "errors=remount-ro"})

    def test_managed_config_cannot_silently_disable_admission(self):
        with patch.dict(os.environ, {"MICROSTRUCTURE_MANAGED_LINUX": "1", "COLLECTOR_CONFIG": str(self.root/"missing.json")}), patch.object(sys, "platform", "linux"):
            with self.assertRaises(FileNotFoundError):
                storage.deployment_config()

    def test_uuid_mismatch(self):
        self.mount["device"] = "8:99"
        self.blocked("STORAGE_UUID_MISMATCH")

    def test_filesystem_type_and_bind_subtree(self):
        self.mount["fstype"] = "xfs"
        self.blocked("STORAGE_FSTYPE_MISMATCH")
        self.mount.update(fstype="ext4", root="/other")
        self.blocked("STORAGE_IDENTITY_CHANGED")

    def test_read_only_mount_superblock_and_statvfs(self):
        for key in ("options", "super_options"):
            with patch.dict(self.mount, {key: {"ro"}}):
                self.blocked("STORAGE_READ_ONLY")
        self.capacity.f_flag = os.ST_RDONLY
        self.blocked("STORAGE_READ_ONLY")

    def test_unwritable_and_wrong_permissions(self):
        with patch.object(os, "access", return_value=False):
            self.blocked("STORAGE_PATH_UNWRITABLE")
        Path(self.config["factual_root"]).chmod(0o777)
        self.modes[Path(self.config["factual_root"])] = 0o777
        self.blocked("STORAGE_PATH_PERMISSIONS")

    def test_service_cannot_replace_data_roots(self):
        with patch.object(os, "access", return_value=True):
            self.blocked("STORAGE_MOUNT_PERMISSIONS")

    def test_low_space_and_inode_exhaustion(self):
        self.capacity.f_bavail = 50*1024**3-1
        self.blocked("STORAGE_CAPACITY_LOW")
        self.capacity.f_bavail = 100*1024**3
        self.capacity.f_favail = 0
        self.blocked("STORAGE_CAPACITY_LOW")

    def test_device_loss(self):
        exists = Path.exists
        with patch.object(Path, "exists", lambda p: False if p.as_posix().startswith("/sys/dev/block/") else exists(p)):
            self.blocked("STORAGE_DEVICE_LOST")

    @unittest.skipUnless(sys.platform == "linux", "POSIX symlink creation")
    def test_symlink_escape(self):
        alias = Path(self.config["factual_root"]) / "escape"
        alias.symlink_to(self.root)
        self.blocked("STORAGE_PATH_ESCAPE", paths=[alias / "out.json"])
        alias.unlink()

    def test_nested_mount(self):
        sub = {**self.mount, "id": "8", "target": self.config["factual_root"]}
        with patch.object(storage, "mount_table", return_value=[self.mount, sub]):
            self.blocked("STORAGE_PATH_DEVICE")

    def test_factual_guard_no_fallback_write_and_cached_path_check(self):
        with patch.object(storage, "deployment_config", return_value=self.config):
            storage.admit_paths([Path(self.config["factual_root"]) / "new.json"])
            with self.assertRaisesRegex(storage.StorageBlocked, "STORAGE_PATH_ESCAPE"):
                storage.admit_paths([self.root / "os-output.json"])
            self.assertFalse((self.root / "os-output.json").exists())

    @unittest.skipUnless(sys.platform == "linux", "POSIX directory FD/fsync")
    def test_probe_write_and_fsync_failure_propagate(self):
        for operation, reason in (("write", "STORAGE_WRITE_FAILED"), ("fsync", "STORAGE_FSYNC_FAILED")):
            original = getattr(os, operation)
            calls = 0
            def fail_once(*args):
                nonlocal calls
                calls += 1
                if calls == 1:
                    raise OSError(errno.EIO, "synthetic I/O failure")
                return original(*args)
            with patch.object(os, operation, side_effect=fail_once):
                self.blocked(reason, probe=True)
            self.assertFalse(list(self.hot.rglob(".storage-health-*")))

    @unittest.skipUnless(sys.platform == "linux", "POSIX directory FD/fsync")
    def test_probe_success_and_device_race_before_create(self):
        self.assertEqual(storage.health(self.config, probe=True)["result"], "PASS")
        with patch.object(os, "fstat", return_value=SimpleNamespace(st_dev=-1)):
            self.blocked("STORAGE_IDENTITY_CHANGED", probe=True)
        self.assertFalse(list(self.hot.rglob(".storage-health-*")))


@unittest.skipUnless(sys.platform == "linux", "Linux process adapter")
class RuntimeStorageTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("systemd-analyze"), "systemd tools unavailable")
    def test_unit_dependencies_verify_with_synthetic_mount_unit(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            unit = root / "microstructure-collector.service"
            source = Path(__file__).resolve().parents[2] / "deploy/linux/systemd" / unit.name
            unit.write_text(source.read_text())
            mount = "srv-microstructure-hot.mount"
            for line in (f"BindsTo={mount}", "AssertPathIsMountPoint=/srv/microstructure/hot",
                         "RequiresMountsFor=/srv/microstructure/hot", "Restart=no", "KillMode=mixed"):
                self.assertIn(line, unit.read_text())
            self.assertIn(mount, next(line for line in unit.read_text().splitlines() if line.startswith("After=")))
            (root / mount).write_text("[Mount]\nWhat=/dev/disk/by-uuid/synthetic-storage-fixture\nWhere=/srv/microstructure/hot\nType=ext4\n")
            result = subprocess.run(["systemd-analyze", "verify", str(unit)], timeout=10, capture_output=True, text=True,
                                    env={**os.environ, "SYSTEMD_UNIT_PATH": str(root) + ":"})
            self.assertEqual(result.returncode, 0, result.stderr)

    def test_supervisor_terminates_on_identity_change_fault_and_timeout(self):
        import linux_collector as collector
        for mode, reason in (("changed", "STORAGE_IDENTITY_CHANGED"), ("io", "STORAGE_FSYNC_FAILED"), ("hang", "STORAGE_CHECK_TIMEOUT")):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                report = dict(result="PASS", mount_id="8", device="8:1", uuid="fixture", fstype="ext4")
                code = "print(" + repr(json.dumps(report)) + ")"
                if mode == "io":
                    code = "print('{\"result\":\"FAIL\",\"reason\":\"STORAGE_FSYNC_FAILED\"}'); raise SystemExit(1)"
                if mode == "hang":
                    code = "import time; time.sleep(60)"
                start = time.monotonic()
                with patch.object(storage, "CHECK_SECONDS", 0.2):
                    receipt = collector.supervise([sys.executable, "-c", "import time; time.sleep(60)"],
                        env=os.environ.copy(), cwd=root, state=root, grace=0.2,
                        storage_command=[sys.executable, "-c", code], storage_identity={**report, "mount_id": "7"})
                self.assertLess(time.monotonic()-start, 4)
                self.assertEqual(receipt["storage_failure"], reason)
                self.assertNotEqual(receipt["exit_code"], 0)
                self.assertEqual(json.loads((root / "storage-health.json").read_text())["reason"], reason)

    def test_protected_underlying_directory_denies_unprivileged_fallback(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            root.chmod(0o755)
            hidden = root / "underlying-hot"
            hidden.mkdir(mode=0o555)
            def unprivileged():
                if os.geteuid() == 0:
                    os.setgroups([])
                    os.setgid(65534)
                    os.setuid(65534)
            attempt = subprocess.run([sys.executable, "-c", "from pathlib import Path; import sys; (Path(sys.argv[1])/'factual').mkdir()", str(hidden)],
                                     preexec_fn=unprivileged, capture_output=True, timeout=5)
            self.assertNotEqual(attempt.returncode, 0)
            self.assertIn(b"PermissionError", attempt.stderr)
            self.assertEqual(list(hidden.iterdir()), [])


class CompletionRaceTests(unittest.TestCase):
    def setUp(self):
        if sys.platform != "linux":
            self.enterContext(patch.dict(sys.modules, {name: SimpleNamespace() for name in ("pwd", "grp", "fcntl")}))
            self.enterContext(patch.object(signal, "SIGKILL", 9, create=True))
            original = Path.read_text
            self.enterContext(patch.object(Path, "read_text", lambda p, *a, **kw:
                "fixture-boot" if p.as_posix() == "/proc/sys/kernel/random/boot_id" else original(p, *a, **kw)))

    def test_deployed_config_requires_valid_storage_identity_and_rejects_unknown_keys(self):
        import linux_collector as collector
        config = json.loads((collector.REPO / "deploy/linux/collector.example.json").read_text())
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for key in (*collector.ROOT_KEYS, "hot_root", "node", "python"):
                config[key] = str(root / key)
            config["expected_commit"] = "a" * 40
            target = root / "collector.json"
            target.write_text(json.dumps(config))
            self.assertEqual(collector.configuration(target), config)
            for change in ({"hot_uuid": "invalid"}, {"hot_fstype": "xfs"}, {"unexpected": True}):
                target.write_text(json.dumps({**config, **change}))
                with self.assertRaises(ValueError):
                    collector.configuration(target)
            for key in ("hot_uuid", "hot_fstype"):
                target.write_text(json.dumps({k: v for k, v in config.items() if k != key}))
                with self.assertRaises(ValueError):
                    collector.configuration(target)

    def completion(self, driver_at, probe_at, *, failed=False, monitored=True, terminate_cleanly=False):
        """Deterministic process scheduling; execute the real supervisor and receipt writes."""
        import linux_collector as collector
        clock = [0.0]
        identity = dict(mount_id="7", device="8:1", uuid="fixture", fstype="ext4")
        observation = dict(result="FAIL", reason="STORAGE_FSYNC_FAILED") if failed else dict(result="PASS", **identity)
        class Process:
            pid = 987654
            def __init__(self, at, code):
                self.at, self.code, self.returncode = at, code, None
                self.stdout = io.StringIO(json.dumps(observation))
            def poll(self):
                if clock[0] >= self.at:
                    self.returncode = self.code
                return self.returncode
            def wait(self, **kwargs):
                assert self.poll() is not None, "unexpected unbounded wait"
                return self.returncode
            def send_signal(self, _):
                if terminate_cleanly:
                    self.at, self.code = clock[0], 0
            def kill(self):
                self.at, self.code = clock[0], -9
        driver, probe = Process(driver_at, 0), Process(probe_at, 1 if failed else 0)
        def sleep(seconds):
            clock[0] += seconds
            assert clock[0] < 1, "completion exceeded bound"
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory)
            with patch.object(collector.subprocess, "Popen", side_effect=[driver, probe]) as launch, \
                    patch.object(collector.psutil, "Process", return_value=SimpleNamespace(create_time=lambda: 0)), \
                    patch.object(collector.os, "killpg", side_effect=ProcessLookupError, create=True), \
                    patch.object(collector.time, "monotonic", side_effect=lambda: clock[0]), \
                    patch.object(collector.time, "sleep", side_effect=sleep), \
                    patch.object(storage, "CHECK_SECONDS", 0.2):
                result = collector.supervise(["driver"], env={}, cwd=state, state=state, grace=0.3,
                    storage_command=["probe"] if monitored else None, storage_identity=identity)
            health = json.loads((state / "storage-health.json").read_text()) if (state / "storage-health.json").exists() else None
        return result, health, clock[0], launch.call_count

    def assert_storage_failure(self, result, health, reason="STORAGE_FSYNC_FAILED"):
        self.assertNotEqual(result["exit_code"], 0)
        self.assertEqual(result["storage_failure"], reason)
        self.assertEqual(health["reason"], reason)

    def test_completed_failed_probe_survives_driver_exit(self):
        # A/B: both finish between loop iterations; driver is polled first.
        result, health, _, _ = self.completion(0.05, 0.025, failed=True)
        self.assert_storage_failure(result, health)

    def test_simultaneous_completion(self):
        result, health, _, _ = self.completion(0.05, 0.05, failed=True)
        self.assert_storage_failure(result, health)

    def test_failure_before_driver_exit_stays_sticky_after_clean_term(self):
        # C/H: TERM produces driver exit 0, but cannot erase the probe failure.
        result, health, _, _ = self.completion(0.5, 0, failed=True, terminate_cleanly=True)
        self.assert_storage_failure(result, health)
        self.assertEqual(result["driver_exit_code"], 0)

    def test_pending_probe_gets_original_deadline_and_can_succeed(self):
        result, health, elapsed, launches = self.completion(0.05, 0.15)
        self.assertEqual(result["exit_code"], 0)
        self.assertIsNone(result["storage_failure"])
        self.assertEqual(health["result"], "PASS")
        self.assertGreaterEqual(elapsed, 0.15)
        self.assertEqual(launches, 2)

    def test_pending_probe_timeout_after_driver_exit(self):
        result, health, elapsed, _ = self.completion(0.05, float("inf"))
        self.assert_storage_failure(result, health, "STORAGE_CHECK_TIMEOUT")
        self.assertLess(elapsed, 0.3)

    def test_successful_probe_and_driver(self):
        result, health, _, _ = self.completion(0.05, 0)
        self.assertEqual(result["exit_code"], 0)
        self.assertEqual(health["result"], "PASS")

    def test_ordinary_unmonitored_completion(self):
        result, health, _, launches = self.completion(0.05, 0, monitored=False)
        self.assertEqual(result["exit_code"], 0)
        self.assertIsNone(health)
        self.assertEqual(launches, 1)

    def test_no_new_probe_after_immediate_driver_completion(self):
        result, health, _, launches = self.completion(0, 0)
        self.assertEqual(result["exit_code"], 0)
        self.assertIsNone(health)
        self.assertEqual(launches, 1)

    def test_failure_survives_native_acceptance_and_finalize(self):
        import linux_collector as collector
        from owned_lifetime_state import read
        for operation in ("capture", "recover"):
            with self.subTest(operation=operation), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                runtime, factual = root / "runtime", root / "factual"
                runtime.mkdir(); factual.mkdir()
                config = dict(runtime_root=str(runtime), factual_root=str(factual), run_id="fixture",
                    operation=operation, duration_ms=1, shutdown_seconds=1, service_unit="fixture.service", python=sys.executable,
                    node=sys.executable, temporary_root=str(root))
                info = dict(MainPID=str(os.getpid()), InvocationID="fixture", ControlGroup="/fixture.service", KillMode="mixed")
                receipt = dict(exit_code=0, driver_exit_code=0, remaining_group=False, storage_failure="STORAGE_FSYNC_FAILED")
                with patch.object(collector, "preflight", return_value={"storage": {}}), \
                        patch.object(collector, "systemd_properties", return_value=info), \
                        patch.object(collector, "control_group", return_value="/fixture.service"), \
                        patch.object(collector, "cgroup_processes", return_value=[]), \
                        patch.object(collector, "supervise", return_value=receipt), \
                        patch.object(collector, "native_terminal", return_value={"verdict": "PASS"}) as native, \
                        patch.dict(os.environ, {"INVOCATION_ID": "fixture"}):
                    self.assertNotEqual(collector.run(config), 0)
                    state = runtime / read(runtime / "active.json")["attempt"]
                    before = (state / "lifecycle.json").read_bytes()
                    collector.finalize(config)
                    self.assertEqual((state / "lifecycle.json").read_bytes(), before)
                native.assert_not_called()
                self.assertEqual(read(state / "lifecycle.json")["status"], "FAIL")
                self.assertEqual(read(state / "lifecycle.json")["storage_failure"], "STORAGE_FSYNC_FAILED")
                self.assertEqual(read(state / "external-terminal.json")["classification"], "STORAGE_FSYNC_FAILED")
                self.assertFalse(list(factual.rglob("*certificate*")))


if __name__ == "__main__":
    unittest.main()

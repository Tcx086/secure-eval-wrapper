"""Synthetic processes only. No exchange, service installation or live capture."""
from contextlib import ExitStack
import json
import os
from pathlib import Path
import signal
import stat
import types
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import psutil

if sys.platform == "linux":
    import linux_collector as collector
    import owned_lifetime_state as lifetime

HERE = Path(__file__).resolve()


def wait_for(predicate, seconds=8):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.02)
    raise AssertionError("synthetic process did not reach the expected state")


DRIVER = r'''
import json, os, pathlib, signal, subprocess, sys, time
root, mode = pathlib.Path(sys.argv[1]), sys.argv[2]
if mode == 'normal': sys.exit(0)
if mode == 'failure': sys.exit(23)
grandchild = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])
def stop(*_):
    if mode == 'stubborn': return
    # Represent a durable flush before acknowledging shutdown.
    (root / 'flushed').write_text('durable')
    grandchild.terminate(); grandchild.wait()
    sys.exit(0)
signal.signal(signal.SIGTERM, stop)
if mode == 'planned': signal.signal(signal.SIGUSR2, stop)
(root / 'ready.json').write_text(json.dumps({'driver': os.getpid(), 'grandchild': grandchild.pid}))
while True: time.sleep(.02)
'''


def fixture_owner(root, mode):
    with lifetime.locked(root) as acquired:
        if not acquired:
            return 2
        result = collector.supervise([sys.executable, "-B", "-c", DRIVER, str(root), mode],
                                    env={**os.environ, **({'MICROSTRUCTURE_CANARY_DEADLINE_MS': str(int(time.time()*1000)+300)} if mode == 'planned' else {})}, cwd=root, state=root,
                                    # Real child scheduling on a shared CI runner is not a
                                    # subsecond contract. Keep the forced-stop fixture short.
                                    grace=0.3 if mode == 'stubborn' else 3)
        lifetime.atomic_save(root / "result.json", result)
        return result["exit_code"]


@unittest.skipUnless(sys.platform == "linux", "Linux process/cgroup adapter")
class LifecycleTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def launch(self, mode):
        owner = subprocess.Popen([sys.executable, "-B", str(HERE), "--owner-fixture", str(self.root), mode])
        def cleanup():
            if owner.poll() is None:
                owner.kill()
            owner.wait()
            driver = lifetime.read(self.root / "driver.json")
            if driver:
                try:
                    os.killpg(driver["pid"], signal.SIGKILL)
                except ProcessLookupError:
                    pass
        self.addCleanup(cleanup)
        return owner

    def assert_gone(self, pid):
        def stopped():
            try:
                return psutil.Process(pid).status() == psutil.STATUS_ZOMBIE
            except psutil.NoSuchProcess:
                return True
        wait_for(stopped)

    def test_planned_cutoff_drains_without_ordinary_interruption_receipt(self):
        owner=self.launch('planned')
        wait_for(lambda: (self.root/'ready.json').exists())
        time.sleep(.35)
        owner.send_signal(signal.SIGUSR2)
        self.assertEqual(owner.wait(timeout=8),0)
        result=lifetime.read(self.root/'result.json')
        self.assertIsNone(result['signal'])
        self.assertFalse(result['forced'])
        self.assertFalse(result['remaining_group'])
        self.assertEqual((self.root/'flushed').read_text(),'durable')

    def test_early_planned_cutoff_remains_failure(self):
        owner=self.launch('planned')
        wait_for(lambda: (self.root/'ready.json').exists())
        owner.send_signal(signal.SIGUSR2)
        self.assertEqual(owner.wait(timeout=8),143)
        self.assertEqual(lifetime.read(self.root/'result.json')['signal'],signal.SIGTERM)

    def test_untrusted_missing_expired_or_mismatched_canary_window_is_rejected(self):
        config=dict(run_id='test',operation='capture',duration_ms=120000)
        with patch.dict(os.environ, {'MICROSTRUCTURE_CANARY_DEADLINE_MS':'123'}):
            with self.assertRaises(ValueError):collector.canary_environment(config)
        with patch.dict(os.environ, {'MICROSTRUCTURE_CANARY_WINDOW':str(self.root/'missing')}):
            with self.assertRaises(FileNotFoundError):collector.canary_environment(config)
        file=self.root/'window.json';file.write_text('{}')
        with patch.dict(os.environ, {'MICROSTRUCTURE_CANARY_WINDOW':str(file)}):
            with self.assertRaises(ValueError):collector.canary_environment(config)
        config['service_unit']='test.service'
        window=dict(run_id='test',target='test.service',duration_ms=120000,
                    boot_id=Path('/proc/sys/kernel/random/boot_id').read_text().strip(),
                    deadline_monotonic=time.monotonic()+119,deadline_ms=int(time.time()*1000)+119000)
        for issue in ('none','run','target','boot','duration','expired','clock'):
            value=dict(window)
            if issue in ('run','target','boot'):value[{'run':'run_id','target':'target','boot':'boot_id'}[issue]]='wrong'
            if issue=='duration':value['duration_ms']=1
            if issue=='expired':value['deadline_monotonic']=time.monotonic()-1
            if issue=='clock':value['deadline_ms']+=1000
            file.write_text(json.dumps(value))
            with patch.dict(os.environ,{'MICROSTRUCTURE_CANARY_WINDOW':str(file)}), patch.object(Path,'lstat',return_value=types.SimpleNamespace(st_uid=0,st_mode=stat.S_IFREG|0o444)):
                if issue=='none':self.assertEqual(collector.canary_environment(config)['MICROSTRUCTURE_CANARY_DEADLINE_MS'],str(window['deadline_ms']))
                else:
                    with self.assertRaises(ValueError):collector.canary_environment(config)

    def test_normal_completion_and_child_exit_code(self):
        for mode, expected in (("normal", 0), ("failure", 23)):
            with self.subTest(mode=mode):
                owner = self.launch(mode)
                self.assertEqual(owner.wait(timeout=8), expected)
                self.assertEqual(lifetime.read(self.root / "result.json")["driver_exit_code"], expected)

    def test_owner_propagates_failure_and_recovery_has_no_certificate_authority(self):
        cases = (("capture", 23, None, 23), ("capture", 0, None, 1), ("recover", 0, None, 0),
                 ("capture", 23, "FAIL", 23), ("capture", 23, "PASS", 23),
                 ("capture", 0, "FAIL", 1), ("capture", 0, "PASS", 0))
        for index, (operation, child_code, verdict, expected) in enumerate(cases):
            runtime, factual = self.root / f"runtime{index}", self.root / f"factual{index}"
            runtime.mkdir(); factual.mkdir()
            native_path = factual / "run" / "v2-run-certificate.json"
            if verdict:
                native_path.parent.mkdir()
                native_path.write_text(json.dumps({"run_id": "run", "result": verdict}))
            native_bytes = native_path.read_bytes() if verdict else None
            config = {"runtime_root": str(runtime), "factual_root": str(factual), "run_id": "run", "operation": operation,
                      "shutdown_seconds": 1, "service_unit": "synthetic.service", "node": sys.executable,
                      "python": sys.executable, "temporary_root": str(self.root)}
            info = {"MainPID": str(os.getpid()), "InvocationID": "test", "ControlGroup": "/synthetic.service", "KillMode": "mixed"}
            identity = dict(mount_id="7", device="8:1", uuid="synthetic", fstype="ext4")
            original_popen = subprocess.Popen
            with patch.object(collector, "preflight", return_value={"result": "PASS", "storage": identity}), patch.object(collector, "systemd_properties", return_value=info), \
                    patch.object(collector, "control_group", return_value="/synthetic.service"), patch.dict(os.environ, {"INVOCATION_ID": "test"}), \
                    patch.object(collector.linux_storage, "CHECK_SECONDS", 0.2), \
                    patch.object(collector.subprocess, "Popen") as popen, \
                    patch.object(collector, "command", return_value=[sys.executable, "-c", f"raise SystemExit({child_code})"]):
                def launch(args, **kwargs):
                    if "--probe" in args:
                        args = [sys.executable, "-c", "print(" + repr(json.dumps({"result": "PASS", **identity})) + ")"]
                    return original_popen(args, **kwargs)
                popen.side_effect = launch
                self.assertEqual(collector.run(config), expected)
            state = runtime / lifetime.read(runtime / "active.json")["attempt"]
            lifecycle = lifetime.read(state / "lifecycle.json")
            self.assertEqual(lifecycle["status"], "DERIVED_RECOVERY_COMPLETE" if operation == "recover" else "FAIL" if expected else "COMPLETED")
            self.assertEqual(lifecycle["native_terminal"]["verdict"] if lifecycle["native_terminal"] else None, verdict)
            self.assertEqual(native_path.read_bytes() if native_path.exists() else None, native_bytes)
            if expected:
                self.assertEqual(lifetime.read(state / "external-terminal.json")["final_verdict"], "FAIL")

    def test_term_and_int_flush_wait_and_cleanup(self):
        for signum in (signal.SIGTERM, signal.SIGINT):
            with self.subTest(signum=signum):
                (self.root / "ready.json").unlink(missing_ok=True)
                (self.root / "flushed").unlink(missing_ok=True)
                (self.root / "result.json").unlink(missing_ok=True)
                owner = self.launch("graceful")
                wait_for(lambda: (self.root / "ready.json").exists())
                children = lifetime.read(self.root / "ready.json")
                owner.send_signal(signum)
                self.assertEqual(owner.wait(timeout=8), 128 + signum)
                self.assertEqual((self.root / "flushed").read_text(), "durable")
                result = lifetime.read(self.root / "result.json")
                self.assertFalse(result["forced"])
                self.assertEqual(result["driver_exit_code"], 0)
                self.assertEqual(result["signal"], signum)
                for pid in children.values():
                    self.assert_gone(pid)

    def test_bounded_forced_stop_kills_grandchildren(self):
        owner = self.launch("stubborn")
        wait_for(lambda: (self.root / "ready.json").exists())
        children = lifetime.read(self.root / "ready.json")
        start = time.monotonic()
        owner.terminate()
        self.assertEqual(owner.wait(timeout=8), 143)
        self.assertLess(time.monotonic() - start, 5)
        self.assertTrue(lifetime.read(self.root / "result.json")["forced"])
        for pid in children.values():
            self.assert_gone(pid)

    def test_single_writer_and_crash_release(self):
        owner = self.launch("stubborn")
        wait_for(lambda: (self.root / "ready.json").exists())
        self.assertEqual(self.launch("normal").wait(timeout=8), 2)
        with self.assertRaisesRegex(ValueError, "active writer"):
            with collector.probe_lock(self.root / "owner.lock"):
                pass
        wait_for(lambda: lifetime.read(self.root / "driver.json").get("pid"))
        driver = lifetime.read(self.root / "driver.json")
        owner.kill(); owner.wait()
        # Model systemd's final cgroup kill after uncatchable owner death. This
        # harness does not claim to exercise a real system manager/reboot.
        os.killpg(driver["pid"], signal.SIGKILL)
        with lifetime.locked(self.root) as acquired:
            self.assertTrue(acquired)
        for pid in lifetime.read(self.root / "ready.json").values():
            self.assert_gone(pid)

    def prior(self):
        attempt = "a" * 32
        state = self.root / attempt
        state.mkdir()
        dispatch = {"backend": "linux-systemd-v1", "state_root": str(state), "dispatch_id": attempt,
                    "run_root": str(self.root / "facts" / "run"), "run_id": "run", "control_group": "/synthetic.service",
                    "task_identity": "synthetic.service", "invocation_id": "test"}
        lifetime.atomic_save(state / "dispatch.json", dispatch)
        lifetime.atomic_save(self.root / "active.json", {"attempt": attempt})
        return dispatch

    def test_stale_restart_requires_explicit_recovery_and_retains_failure(self):
        dispatch = self.prior()
        config = {"runtime_root": str(self.root), "factual_root": str(self.root / "facts"), "run_id": "run", "operation": "capture"}
        with patch.object(collector, "cgroup_processes", return_value=[]):
            with self.assertRaisesRegex(ValueError, "explicit recovery"):
                collector.prior_check(config)
            config["operation"] = "recover"
            self.assertEqual(collector.prior_check(config), dispatch)
            collector.finalize(config)
            terminal = Path(dispatch["state_root"]) / "external-terminal.json"
            original = terminal.read_bytes()
            collector.finalize(config)
            self.assertEqual(terminal.read_bytes(), original)
            self.assertEqual(json.loads(original)["final_verdict"], "FAIL")
            self.assertFalse((Path(dispatch["run_root"]) / "v2-run-certificate.json").exists())

    def test_finalization_refuses_remaining_cgroup_worker(self):
        dispatch = self.prior()
        with patch.object(collector, "cgroup_processes", return_value=[{"pid": os.getpid() + 1}]):
            with self.assertRaisesRegex(ValueError, "cleanup not complete"):
                collector.finalize({"runtime_root": str(self.root)})
        self.assertFalse((Path(dispatch["state_root"]) / "lifecycle.json").exists())

    def test_native_owner_proof_requires_same_invocation_pid_boot_and_cgroup(self):
        dispatch = self.prior()
        state = Path(dispatch["state_root"])
        identity = {"pid": os.getpid(), "created": psutil.Process().create_time(),
                    "boot_id": Path("/proc/sys/kernel/random/boot_id").read_text().strip()}
        self.assertFalse(lifetime.alive({**identity, "created": identity["created"] - 1}))
        lifetime.atomic_save(state / "owner.json", identity)
        info = {"MainPID": str(os.getpid()), "InvocationID": "test", "ControlGroup": dispatch["control_group"],
                "ActiveState": "active", "KillMode": "mixed"}
        with patch.object(collector, "control_group", return_value=dispatch["control_group"]), patch.object(collector, "systemd_properties", return_value=info):
            self.assertEqual(lifetime.scheduler(dispatch)["state"], 4)
            for key, value in (("MainPID", "1"), ("InvocationID", "stale"), ("ControlGroup", "/other"), ("KillMode", "process")):
                with self.subTest(key=key), patch.dict(info, {key: value}), self.assertRaises(ValueError):
                    lifetime.scheduler(dispatch)
            with lifetime.locked(state) as acquired:
                self.assertTrue(acquired)
                with lifetime.locked(state) as duplicate:
                    self.assertFalse(duplicate)


@unittest.skipUnless(sys.platform == 'linux', 'Linux maintenance admission')
class MaintenanceAdmissionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        source = self.root / 'deploy/linux/maintenance/acquisition-maintenance-policy'
        source.parent.mkdir(parents=True)
        source.write_bytes(b'pinned helper')
        self.helper = self.root / 'installed-helper'
        self.helper.write_bytes(source.read_bytes())
        self.config = dict(service_unit='test.service', duration_ms=60001, shutdown_seconds=120)
        for target, key, value in ((collector, 'REPO', self.root),
                                   (collector, 'Path', lambda _: self.helper),
                                   (Path, 'lstat', lambda p: types.SimpleNamespace(st_uid=0, st_mode=stat.S_IFREG | 0o755))):
            mocked = patch.object(target, key, value); mocked.start(); self.addCleanup(mocked.stop)

    def test_missing_or_changed_pinned_helper_never_executes(self):
        self.helper.write_bytes(b'wrong release')
        with patch.object(collector.subprocess, 'run') as execute, self.assertRaisesRegex(ValueError, 'pinned release'):
            collector.maintenance_admission(self.config)
        execute.assert_not_called()

    def test_active_capture_passes_original_duration_plus_drain_and_records_observation(self):
        response = dict(result='PASS', unit='test.service', policy={'mode': 'ACQUISITION_PROTECTED'})
        with patch.object(collector.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, json.dumps(response), '')) as execute:
            self.assertEqual(collector.maintenance_admission(self.config, active=True), response)
        command = execute.call_args.args[0]
        self.assertEqual(command[:2], ['/usr/bin/python3', '-I'])
        self.assertIn('--require-active', command)
        self.assertEqual(command[command.index('--seconds') + 1], '181')

    def test_policy_failure_diagnostic_and_invalid_response_fail_closed(self):
        for code, body, error in ((2, '', 'effective APT gate missing'), (0, '{"result":"FAIL"}', '')):
            with patch.object(collector.subprocess, 'run', return_value=subprocess.CompletedProcess([], code, body, error)), self.assertRaises(ValueError):
                collector.maintenance_admission(self.config)


@unittest.skipUnless(sys.platform == "linux", "Linux deployment preflight")
class PreflightTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.root.chmod(0o755)
        self.config = json.loads((HERE.parents[2] / "deploy/linux/collector.example.json").read_text())
        self.config.update(expected_commit="a" * 40, node=sys.executable, python=sys.executable,
                           run_id="run", hot_root=str(self.root / "hot"))
        Path(self.config["hot_root"]).mkdir(mode=0o755)
        for key in collector.ROOT_KEYS:
            parent = Path(self.config["hot_root"]) if key in ("factual_root", "staging_root", "dataset_root") else self.root
            self.config[key] = str(parent / key)
            Path(self.config[key]).mkdir(mode=0o750 if key == "dataset_root" else 0o700)
        self.config["archive_root"] = None
        self.chrony = "Reference ID : 1234 (time.example)\nStratum : 2\nSystem time : 0.001 seconds slow of NTP time\nLeap status : Normal"

    def external(self, command, **kwargs):
        if command[0] == "git":
            return "a" * 40 if "rev-parse" in command else ""
        if "--version" in command:
            return "v22.23.2"
        if command[0] == "chronyc":
            return self.chrony
        if "microstructure-v2-path-preflight" in command:
            return '{"result":"PASS"}'
        return ""

    def host(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        uid, gid, readers = 1001, 1001, 1002
        original_stat = Path.stat
        def metadata(path, *args, **kwargs):
            info = original_stat(path, *args, **kwargs)
            if str(path) in [self.config[key] for key in collector.ROOT_KEYS]:
                values = list(info)
                values[4:6] = [uid, readers if str(path) == self.config["dataset_root"] else gid]
                return os.stat_result(values)
            return info
        from types import SimpleNamespace
        stack.enter_context(patch.object(collector.pwd, "getpwnam", return_value=SimpleNamespace(pw_uid=uid)))
        stack.enter_context(patch.object(collector.grp, "getgrnam", side_effect=lambda name: SimpleNamespace(gr_gid=readers if name == self.config["research_group"] else gid)))
        stack.enter_context(patch.object(os, "geteuid", return_value=uid))
        stack.enter_context(patch.object(os, "getegid", return_value=gid))
        stack.enter_context(patch.object(Path, "stat", metadata))
        stack.enter_context(patch.object(Path, "is_mount", return_value=True))
        stack.enter_context(patch.object(os, "access", side_effect=lambda path, mode: Path(path) != collector.REPO))
        stack.enter_context(patch.object(collector, "output", side_effect=self.external))
        stack.enter_context(patch.object(collector, "verify_build", return_value={"artifact_sha256": "fixture"}))
        stack.enter_context(patch.object(collector, "maintenance_admission", return_value={"result": "PASS"}))
        stack.enter_context(patch.object(collector.shutil, "disk_usage", return_value=SimpleNamespace(free=10**12)))
        stack.enter_context(patch.object(collector.linux_storage, "health", return_value={"result": "PASS"}))
        # Storage/ownership preflight is isolated from native certification dependencies.
        stack.enter_context(patch.dict(sys.modules, {
            "backtest.discovery.data.v2_manifest": SimpleNamespace(load_manifest=lambda: {"products": [1]}),
            "backtest.discovery.data.node_role": SimpleNamespace(NodeRoots=lambda **kwargs: None)}))
        stack.enter_context(patch.dict(os.environ, {"MICROSTRUCTURE_ROLE": "COLLECTOR"}))
        return stack

    def test_compiled_launch_and_build_mismatch_fail_closed(self):
        self.host()
        args = collector.command(self.config, "capture")
        self.assertEqual(args[1], str(collector.REPO / "runtime/dist/src/cli.js"))
        self.assertNotIn("--import", args)
        selected = collector.command({**self.config, "producer_barrier_schema": "v2-producer-barrier-v2"}, "capture")
        self.assertEqual(selected[-2:], ["--producer-barrier-schema", "v2-producer-barrier-v2"])
        self.assertNotIn("--producer-barrier-schema", collector.command(self.config, "recover"))
        with patch.object(collector, "verify_build", side_effect=ValueError("build mismatch")), self.assertRaisesRegex(ValueError, "build mismatch"):
            collector.preflight(self.config)

    def test_read_only_success_without_hdd(self):
        self.host()
        before = sorted(str(p) for p in self.root.rglob("*"))
        report = collector.preflight(self.config)
        self.assertEqual(report["result"], "PASS")
        self.assertEqual(report['maintenance'], {'result': 'PASS'})
        self.assertFalse(report["archive_required"])
        self.assertFalse(report["archive_present"])
        self.assertEqual(report["minimum_free_bytes"], 50 * 1024**3)
        self.assertEqual(report["clock"]["offset_seconds"], 0.001)
        self.assertEqual(before, sorted(str(p) for p in self.root.rglob("*")))

    def test_missing_maintenance_fails_before_capture_or_owner_dispatch(self):
        self.host()
        with patch.object(collector, 'maintenance_admission', side_effect=ValueError('missing effective maintenance gate')), \
             self.assertRaisesRegex(ValueError, 'maintenance gate'):
            collector.run(self.config)
        self.assertFalse((Path(self.config['factual_root']) / self.config['run_id']).exists())
        self.assertFalse((Path(self.config['runtime_root']) / 'active.json').exists())

    def test_explicit_original_commit_recovery_does_not_require_new_capture_admission(self):
        self.host()
        with patch.object(collector, 'maintenance_admission') as maintenance, patch.object(collector, 'output', side_effect=self.external):
            self.config['operation'] = 'recover'
            root = Path(self.config['factual_root']) / self.config['run_id']
            root.mkdir()
            (root / 'v2-run-contract.json').write_text(json.dumps({'commit_sha': self.config['expected_commit']}))
            self.assertIsNone(collector.preflight(self.config)['maintenance'])
        maintenance.assert_not_called()

    def test_explicit_role_and_linux_required(self):
        self.host()
        for role in ("", "RESEARCH"):
            with patch.dict(os.environ, {"MICROSTRUCTURE_ROLE": role}), self.assertRaisesRegex(ValueError, "explicit"):
                collector.preflight(self.config)
        with patch.object(sys, "platform", "win32"), self.assertRaisesRegex(ValueError, "Linux"):
            collector.preflight(self.config)

    def test_missing_mount_permissions_and_disk_fail_closed(self):
        self.host()
        with patch.object(Path, "is_mount", return_value=False), self.assertRaisesRegex(ValueError, "mount"):
            collector.preflight(self.config)
        Path(self.config["dataset_root"]).chmod(0o770)
        with self.assertRaisesRegex(ValueError, "ownership/mode"):
            collector.preflight(self.config)
        Path(self.config["dataset_root"]).chmod(0o750)
        from types import SimpleNamespace
        with patch.object(collector.shutil, "disk_usage", return_value=SimpleNamespace(free=0)), self.assertRaisesRegex(ValueError, "safety floor"):
            collector.preflight(self.config)

    def test_clock_unsynchronized_nonfinite_and_zero_stratum_rejected(self):
        for text in (self.chrony.replace("Normal", "Not synchronised"), self.chrony.replace("0.001", "nan"), self.chrony.replace("Stratum : 2", "Stratum : 0"), self.chrony.replace("1234", "7F7F0101")):
            with self.subTest(text=text), self.assertRaises(ValueError):
                collector.clock_status(text)

    def test_same_filesystem_and_root_aliases(self):
        self.host()
        original_stat = Path.stat
        def other_filesystem(path, *args, **kwargs):
            info = original_stat(path, *args, **kwargs)
            if str(path) == self.config["staging_root"]:
                values = list(info); values[2] += 1
                return os.stat_result(values)
            return info
        with patch.object(Path, "stat", other_filesystem), self.assertRaisesRegex(ValueError, "share filesystem"):
            collector.preflight(self.config)
        Path(self.config["staging_root"]).rmdir()
        Path(self.config["staging_root"]).symlink_to(self.config["dataset_root"])
        with self.assertRaisesRegex(ValueError, "linked"):
            collector.preflight(self.config)

    def test_config_and_existing_capture_root_rejected(self):
        file = self.root / "config.json"
        for key, value in (("duration_ms", True), ("duration_ms", 86_400_001), ("shutdown_seconds", 151), ("expected_commit", "main"), ("run_id", "../escape")):
            file.write_text(json.dumps({**self.config, key: value}))
            with self.subTest(key=key), self.assertRaises(ValueError):
                collector.configuration(file)
        self.host()
        (Path(self.config["factual_root"]) / "run").mkdir()
        with self.assertRaisesRegex(ValueError, "fresh"):
            collector.preflight(self.config)


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--owner-fixture":
        raise SystemExit(fixture_owner(Path(sys.argv[2]), sys.argv[3]))
    unittest.main()

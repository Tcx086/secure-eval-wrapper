import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from contextlib import redirect_stdout
from io import StringIO

spec = importlib.util.spec_from_file_location("chrony_recovery", Path(__file__).with_name("recover.py"))
recovery = importlib.util.module_from_spec(spec)
spec.loader.exec_module(recovery)


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.observed = dict(process_running=True, network_route_available=True, offline=8, online=0,
                             unresolved=0, synchronized=False, fresh_observation=False)

    def run_command(self, *args):
        self.calls.append(args)

    def test_offline_network_return_duplicate_event_and_event_missed_timer(self):
        state = recovery.recover({}, {**self.observed, "network_route_available": False}, 0, "boot", self.run_command)
        self.assertEqual(state["status"], "WAITING_FOR_NETWORK")
        self.assertEqual(self.calls, [])
        state = recovery.recover(state, self.observed, 60, "boot", self.run_command)
        self.assertEqual(self.calls, [("chronyc", "online"), ("chronyc", "refresh")])
        recovery.recover(state, self.observed, 60, "boot", self.run_command)
        self.assertEqual(len(self.calls), 2)
        # No network event is required: a later timer invocation repairs polling.
        recovery.recover(state, self.observed, 121, "boot", self.run_command)
        self.assertEqual(len(self.calls), 4)

    def test_delay_fresh_sync_resets_backoff_and_online_is_not_sync(self):
        state = recovery.recover({}, self.observed, 0, "boot", self.run_command)
        stale = {**self.observed, "offline": 0, "online": 8}
        state = recovery.recover(state, stale, 10, "boot", self.run_command)
        self.assertEqual(state["status"], "WAITING_FOR_FRESH_SYNC")
        state = recovery.recover(state, {**stale, "synchronized": True, "fresh_observation": True}, 90, "boot", self.run_command)
        self.assertEqual(state["status"], "SYNCHRONIZED")
        self.assertEqual(state["attempts"], 0)

    def test_bounded_retries_command_failure_and_boot_change(self):
        state = {}
        now = 0
        for delay in recovery.BACKOFF:
            state = recovery.recover(state, self.observed, now, "boot", self.run_command)
            self.assertEqual(state["next_attempt"], now + delay)
            now += delay
        exhausted = recovery.recover(state, self.observed, now-1, "boot", self.run_command)
        self.assertEqual(exhausted["status"], "RETRY_EXHAUSTED")
        calls = len(self.calls)
        recovery.recover(exhausted, self.observed, now-1, "boot", self.run_command)
        self.assertEqual(len(self.calls), calls)
        def unavailable(*args):
            raise subprocess.TimeoutExpired(args, 5)
        failed = recovery.recover(state, self.observed, 1, "new-boot", unavailable)
        self.assertEqual(failed["status"], "RECOVERY_COMMAND_FAILED")
        self.assertEqual(failed["next_attempt"], 61)

    def test_unavailable_process_never_restarted_and_acquisition_is_untouched(self):
        state = recovery.recover({}, {**self.observed, "process_running": False}, 0, "boot", self.run_command)
        self.assertEqual(state["status"], "CHRONY_UNAVAILABLE")
        self.assertEqual(self.calls, [])
        recovery.recover({}, self.observed, 0, "boot", self.run_command)
        self.assertTrue(all(command[0] == "chronyc" and command[1] in ("online", "refresh") for command in self.calls))
        unit = Path(__file__).with_name("microstructure-chrony-recovery.service").read_text()
        self.assertNotIn("PartOf=", unit)
        self.assertNotIn("Requires=", unit)

    def test_crash_after_recovery_command_does_not_bypass_persisted_backoff(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(recovery, "STATE_ROOT", Path(directory)), \
                patch.object(recovery, "observation", return_value=self.observed), redirect_stdout(StringIO()):
            original_recover = recovery.recover
            def interrupted(*args):
                raise KeyboardInterrupt("simulated process death after command side effect")
            with patch.object(recovery, "recover", side_effect=lambda state, obs, mono, boot, **kwargs: original_recover(state, obs, mono, boot, interrupted, **kwargs)):
                # Use the real main -> recover -> command boundary.
                with self.assertRaises(KeyboardInterrupt):
                    recovery.main()
            file = Path(directory) / "status.json"
            self.assertTrue(file.exists(), "the recovery deadline must be durable before commands")
            import json
            state = json.loads(file.read_text())
            self.assertEqual(state["attempts"], 1)
            self.assertEqual(state["status"], "POLLING_RECOVERY_REQUESTED")
            calls = []
            recovery.recover(state, self.observed, state["next_attempt"]-1, state["boot"], lambda *args: calls.append(args))
            self.assertEqual(calls, [])

    def test_failed_deadline_persistence_prevents_recovery_commands(self):
        def full_disk(state):
            raise OSError("synthetic state filesystem failure")
        with self.assertRaises(OSError):
            recovery.recover({}, self.observed, 0, "boot", self.run_command, persist=full_disk)
        self.assertEqual(self.calls, [])

    def test_real_command_output_contract_requires_fresh_external_sync(self):
        tracking = """Reference ID : 12345678 (example)
Stratum : 2
Ref time (UTC) : Wed Oct 21 17:00:00 2026
System time : 0.086 seconds slow of NTP time
Update interval : 64.0 seconds
Leap status : Normal"""
        def probe(*args):
            self.calls.append(args)
            if args[0] == "systemctl": return "active"
            if args[0] == "ip": return '[{"dst":"default","dev":"enp1s0"}]'
            if args[-1] == "activity": return "8 sources online\n0 sources offline\n0 sources with unknown address"
            if args[-1] == "tracking": return tracking
            if args[-1] == "sources": return "^,*,192.0.2.1,2,6,377,10,0,0,0"
            self.fail(args)
        from datetime import datetime, timezone
        now = datetime(2026, 10, 21, 17, 0, 10, tzinfo=timezone.utc).timestamp()
        self.assertTrue(recovery.observation(probe, now)["synchronized"])
        self.assertFalse(recovery.observation(probe, now+3601)["synchronized"])
        tracking = tracking.replace("Normal", "Not synchronised")
        self.assertFalse(recovery.observation(probe, now)["synchronized"])
        tracking = tracking.replace("Not synchronised", "Normal").replace("12345678", "7F7F0101")
        self.assertFalse(recovery.observation(probe, now)["synchronized"])

    @unittest.skipUnless(sys.platform == "linux", "actual Linux flock and atomic filesystem fixture")
    def test_persistent_state_and_duplicate_timer_with_actual_linux_lock(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(recovery, "STATE_ROOT", Path(directory)), \
                patch.object(recovery, "observation", return_value=self.observed), \
                patch.object(recovery, "command", side_effect=self.run_command), redirect_stdout(StringIO()):
            # Defaults are bound at definition time; bind this fixture explicitly.
            original = recovery.recover
            with patch.object(recovery, "recover", side_effect=lambda state, obs, mono, boot, **kwargs: original(state, obs, mono, boot, self.run_command, **kwargs)):
                recovery.main()
                recovery.main()
            import json
            status = json.loads((Path(directory) / "status.json").read_text())
            self.assertEqual(status["attempts"], 1)
            self.assertEqual(len(self.calls), 2)
            self.assertFalse((Path(directory) / "status.json.tmp").exists())


r = recovery


class LinuxAcceptance(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.obs = dict(process_running=True, network_route_available=True, online=0,
                        offline=8, unresolved=0, fresh_observation=False, synchronized=False)

    def recover(self, state=None, now=0, boot='boot', **observations):
        return r.recover(state or {}, {**self.obs, **observations}, now, boot,
                         lambda *args: self.calls.append(args))

    def test_01_network_unavailable(self):
        self.assertEqual(self.recover(network_route_available=False)['status'], 'WAITING_FOR_NETWORK')
        self.assertEqual(self.calls, [])

    def test_02_network_restored(self):
        state = self.recover(network_route_available=False)
        self.assertEqual(self.recover(state, 1)['status'], 'POLLING_RECOVERY_REQUESTED')
        self.assertIn(('chronyc', 'online'), self.calls)

    def test_03_offline_is_not_synced(self):
        self.assertFalse(self.recover()['observation']['synchronized'])

    def test_04_online_commands_do_not_claim_sync(self):
        self.assertEqual(self.recover()['status'], 'POLLING_RECOVERY_REQUESTED')
        self.assertEqual(self.calls, [('chronyc', 'online'), ('chronyc', 'refresh')])

    def test_05_delayed_ntp(self):
        state = self.recover()
        state = self.recover(state, 30, offline=0, online=8)
        self.assertEqual(state['status'], 'WAITING_FOR_FRESH_SYNC')
        self.assertEqual(self.recover(state, 90, offline=0, online=8,
                                     fresh_observation=True, synchronized=True)['status'], 'SYNCHRONIZED')

    def test_06_stale_samples(self):
        self.recover(offline=0, online=8)
        self.assertEqual(self.calls, [('chronyc', 'refresh')])

    def test_07_duplicate_attempt(self):
        state = self.recover()
        self.recover(state, 59)
        self.assertEqual(len(self.calls), 2)

    @unittest.skipUnless(sys.platform == 'linux', 'requires Linux flock')
    def test_08_process_restart_preserves_deadline_and_excludes_duplicate(self):
        import fcntl
        with tempfile.TemporaryDirectory() as directory:
            wrapper = ('import importlib.util,json;from pathlib import Path;'
                       f's=importlib.util.spec_from_file_location("r",{str(Path(r.__file__).resolve())!r});'
                       'r=importlib.util.module_from_spec(s);s.loader.exec_module(r);'
                       f'r.STATE_ROOT=Path({directory!r});'
                       f'r.observation=lambda:{self.obs!r};original=r.recover;'
                       'r.recover=lambda state,obs,mono,boot,**kwargs:original(state,obs,mono,boot,lambda *args:None,**kwargs);r.main()')
            for _ in range(2):
                subprocess.run([sys.executable, '-c', wrapper], check=True, capture_output=True)
            state = json.loads((Path(directory)/'status.json').read_text())
            self.assertEqual(state['attempts'], 1)
            with (Path(directory)/'recovery.lock').open('a') as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                p = subprocess.run([sys.executable, '-c', wrapper], capture_output=True)
                self.assertNotEqual(p.returncode, 0)
            self.assertEqual(json.loads((Path(directory)/'status.json').read_text()), state)
            self.assertFalse((Path(directory)/'status.json.tmp').exists())

    def test_09_retry_backoff(self):
        state, now = {}, 0
        for delay in r.BACKOFF:
            state = self.recover(state, now)
            self.assertEqual(state['next_attempt'], now+delay)
            now += delay
        self.assertEqual(len(self.calls), 12)

    def test_10_retry_exhaustion_and_cooldown(self):
        state, now = {}, 0
        for delay in r.BACKOFF:
            state = self.recover(state, now)
            now += delay
        self.assertEqual(self.recover(state, now-1)['status'], 'RETRY_EXHAUSTED')
        self.assertEqual(len(self.calls), 12)
        self.assertEqual(self.recover(state, now)['attempts'], 1)

    def test_11_command_failure_keeps_rate_limit(self):
        def fail(*args): raise subprocess.TimeoutExpired(args, 5)
        state = r.recover({}, self.obs, 0, 'boot', fail)
        self.assertEqual(state['status'], 'RECOVERY_COMMAND_FAILED')
        self.recover(state, 59)
        self.assertEqual(self.calls, [])

    def test_12_boot_change(self):
        state = self.recover()
        self.assertEqual(self.recover(state, 0, 'different')['attempts'], 1)
        self.assertEqual(len(self.calls), 4)

    def test_13_collector_process_remains_active(self):
        p = subprocess.Popen([sys.executable, '-c', 'import time;time.sleep(15)'])
        try:
            pid = p.pid
            self.recover()
            self.assertIsNone(p.poll())
            self.assertEqual(p.pid, pid)
            self.assertTrue(all(c[0] == 'chronyc' and c[1] in ('online', 'refresh') for c in self.calls))
        finally:
            p.terminate();p.wait(timeout=5)

    def test_14_missed_restoration_event(self):
        state = self.recover(network_route_available=False)
        self.assertEqual(self.recover(state, 300)['status'], 'POLLING_RECOVERY_REQUESTED')


if __name__ == "__main__":
    unittest.main()

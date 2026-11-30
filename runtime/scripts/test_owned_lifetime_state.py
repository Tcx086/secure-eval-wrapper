"""Focused logic checks plus opt-in real Windows Scheduler/owner termination tests.

Logic: python -B runtime/scripts/test_owned_lifetime_state.py
Processes: add --integration --source <original parquet> --output <fresh directory>
           --node <node.exe> --python <data python.exe> --powershell <pwsh.exe>
No live capture; every task and mutable fixture belongs to this test invocation.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
import time
import unittest

import psutil
import owned_lifetime_state as state


class ReconciliationTests(unittest.TestCase):
    @unittest.skipUnless(os.name == "nt", "Windows dispatch/profile plan; Linux path admission has its own tests")
    def test_v2_24h_plan_is_bounded_without_launching(self):
        plan = runpy.run_path(str(Path(__file__).with_name("owned-lifetime.py")))["plan"]
        with tempfile.TemporaryDirectory() as directory:
            manifest = {"mode": "v2-capture", "duration_ms": 86_400_000, "run_id": "fresh-24h",
                        "run_root": str(Path(directory)/"run"), "evidence_root": str(Path(directory)/"owner"),
                        "node": "node"}
            result = plan(manifest)
            self.assertEqual(result["command"][-2:], ["--duration-ms", "86400000"])
            self.assertEqual(Path(result["expected_terminal_artifact"]).name, "v2-run-certificate.json")
            for duration in (0, -1, True, 86_400_001, 86_400_000.0):
                with self.subTest(duration=duration), self.assertRaises(ValueError):
                    plan({**manifest, "duration_ms": duration})

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.dispatch = {"run_id": "test-run", "dispatch_id": "unique-dispatch", "task_identity": "isolated-test",
                         "job_name": "Microstructure-Test-" + self.root.name,
                         "state_root": str(self.root), "evidence_root": str(self.root), "run_root": str(self.root),
                         "dispatch_timestamp": state.utc(), "expected_terminal_artifact": str(self.root / "combined-report.json")}
        self.snapshot = {"state": 3, "last_result": 1, "last_run_time": "fixed", "instances": []}
        self.now = 1000

    def check(self, **overrides):
        return state.reconcile(self.dispatch, **{ "query": lambda _: self.snapshot,
                               "processes": lambda *_: [], "clock": lambda: self.now, **overrides})

    def ready(self):
        self.assertEqual(self.check()["status"], "GRACE")
        self.now += state.GRACE_SECONDS

    def native(self, verdict="PASS"):
        state.atomic_save(Path(self.dispatch["expected_terminal_artifact"]), {"run_id": "test-run", "readiness_result": verdict})

    def test_missing_terminal_and_duplicate_invocations(self):
        self.ready()
        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(lambda _: self.check(), range(2)))
        result = self.check()
        original = (self.root / "external-terminal.json").read_bytes()
        self.assertEqual(result["final_verdict"], "FAIL")
        self.assertEqual(result["classification"], "OWNER_OR_TASK_TERMINATED")
        self.assertEqual(result["run_id"], "test-run")
        self.assertTrue(any(row.get("final_verdict") == "FAIL" for row in results))
        self.assertEqual(self.check(), result)
        self.assertEqual((self.root / "external-terminal.json").read_bytes(), original)

    def test_native_success_and_failure_before_reconciliation(self):
        for verdict in ("PASS", "FAIL", "PENDING_VALIDATION"):
            self.native(verdict)
            self.assertEqual(self.check()["native_terminal"]["verdict"], verdict)
        self.assertFalse((self.root / "external-terminal.json").exists())

    def test_native_publication_during_reconciliation(self):
        self.ready()
        calls = 0
        def query(_):
            nonlocal calls
            calls += 1
            if calls == 2:
                self.native()
            return self.snapshot
        self.assertEqual(self.check(query=query)["status"], "NATIVE_TERMINAL_PRESENT")
        self.assertFalse((self.root / "external-terminal.json").exists())

    def test_run_linked_integrity_failure_overrides_prior_native_success(self):
        self.native()
        state.atomic_save(self.root/"terminal-failure.json", {"run_id": "test-run", "result": "FAIL"})
        self.assertEqual(self.check()["native_terminal"]["verdict"], "FAIL")
        state.atomic_save(self.root/"terminal-failure.json", {"run_id": "another-run", "result": "FAIL"})
        self.assertEqual(self.check()["native_terminal"]["verdict"], "PASS")

    def test_query_failure_resets_grace(self):
        self.ready()
        def unavailable(_):
            raise RuntimeError("Scheduler temporarily unavailable")
        self.assertEqual(self.check(query=unavailable)["status"], "OBSERVATION_UNAVAILABLE")
        self.assertEqual(self.check()["status"], "GRACE")
        self.assertFalse((self.root / "external-terminal.json").exists())

    def test_job_query_failure_and_scheduler_change_defer(self):
        self.ready()
        def denied(*_):
            raise PermissionError("job observation unavailable")
        self.assertEqual(self.check(processes=denied)["status"], "OBSERVATION_UNAVAILABLE")
        self.ready()
        calls = 0
        def restarted(_):
            nonlocal calls
            calls += 1
            return self.snapshot if calls == 1 else {**self.snapshot, "state": 4}
        self.assertEqual(self.check(query=restarted)["status"], "STATE_CHANGED")
        self.assertFalse((self.root / "external-terminal.json").exists())

    def test_owner_lock_restart_scheduler_and_live_descendants(self):
        self.ready()
        with state.locked(self.root):
            self.assertEqual(self.check()["status"], "OWNER_OR_RECONCILER_ACTIVE")
        self.assertEqual(self.check(processes=lambda *_: [{"pid": 999, "created": 1}])["status"], "ACTIVE")
        self.assertEqual(self.check()["status"], "GRACE")
        self.snapshot = {**self.snapshot, "state": 4, "instances": [{"instance_guid": "new-owner"}]}
        self.assertEqual(self.check()["status"], "ACTIVE")
        self.assertFalse((self.root / "external-terminal.json").exists())

    @unittest.skipUnless(os.name == "nt", "Windows Job Object enumeration; Linux invocation/PID proof is tested separately")
    def test_stale_pid_reuse(self):
        process = psutil.Process()
        self.assertTrue(state.alive({"pid": process.pid, "created": process.create_time()}))
        self.assertFalse(state.alive({"pid": process.pid, "created": process.create_time() - 1}))
        state.atomic_save(self.root / "owner.json", {"pid": process.pid, "created": process.create_time() - 1})
        self.ready()
        result = self.check(processes=state.live_processes)
        self.assertEqual(result["final_verdict"], "FAIL")
        self.assertTrue(process.is_running())  # No reused PID is ever killed.

    def test_partial_or_wrong_run_terminal_and_clock_rollback(self):
        Path(self.dispatch["expected_terminal_artifact"]).write_text('{"run_id":')
        self.ready()
        self.now = 999
        self.assertEqual(self.check()["status"], "GRACE")
        state.atomic_save(Path(self.dispatch["expected_terminal_artifact"]), {"run_id": "other-run", "result": "PASS"})
        self.now += state.GRACE_SECONDS
        self.assertEqual(self.check()["final_verdict"], "FAIL")


def integration():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--integration", action="store_true")
    for name in ("source", "output", "node", "python", "powershell"):
        parser.add_argument("--" + name, type=Path, required=True)
    args = parser.parse_args()
    args.output.mkdir()
    scripts = Path(__file__).resolve().parent
    helper = runpy.run_path(str(scripts / "finalizer-lifetime-repro.py"))
    tasks, cases = [], []
    def powershell(script, **env):
        result = subprocess.run([str(args.powershell), "-NoProfile", "-Command", script],
                                env={**os.environ, **env}, capture_output=True, text=True, timeout=30)
        if result.returncode:
            raise RuntimeError(result.stderr)
        return result.stdout
    try:
        for name in ("owner-death", "task-stop", "driver-death", "wrapper-death", "normal-success"):
            data, evidence = args.output / (name + "-data"), args.output / name
            copied = helper["fixture"](args.source, data)
            manifest = {"mode": "offline-fixture", "data_root": str(data), "evidence_root": str(evidence),
                        "fixture_fault": "none" if name == "normal-success" else "owner-wait",
                        "run_id": name, "node": str(args.node), "python": str(args.python),
                        "observer_python": sys.executable, "reconciler_python": sys.executable,
                        "powershell": str(args.powershell)}
            manifest_path = args.output / (name + ".json")
            state.atomic_save(manifest_path, manifest)
            powershell('& $env:TEST_DISPATCHER -Manifest $env:TEST_MANIFEST',
                       TEST_DISPATCHER=str(scripts / "start-owned-lifetime.ps1"), TEST_MANIFEST=str(manifest_path))
            dispatch = state.read(str(manifest_path) + ".task.json")
            tasks.extend([dispatch["task_identity"], dispatch["reconciler_identity"]])
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline:
                owner = state.read(Path(dispatch["state_root"]) / "owner.json")
                heartbeat = state.read(evidence / "heartbeat.json")
                if owner and heartbeat.get("child_pid"):
                    process = psutil.Process(owner["pid"])
                    assert process.create_time() == owner["created"]
                    descendants = process.children(recursive=True)
                    if heartbeat["driver_pid"] in [p.pid for p in descendants] and heartbeat["child_pid"] in [p.pid for p in descendants]:
                        break
                time.sleep(0.01)
            else:
                raise AssertionError(f"no production-equivalent owner/wrapper/driver/finalizer chain: {name}")
            before = state.scheduler(dispatch)
            assert before["state"] == 4 and before["instances"] and before["execution_time_limit"] == "PT0S", before
            receipt = state.read(Path(dispatch["state_root"]) / "task-start.json")
            assert receipt["instance_guid"] in [item["instance_guid"] for item in before["instances"]]
            assert helper["active_job_processes"](dispatch["job_name"]) >= 3
            identities = [{"pid": p.pid, "created": p.create_time()} for p in descendants]
            if name == "owner-death":
                process.kill()  # Actual owner, not its driver's test job.
            elif name == "task-stop":
                powershell('Stop-ScheduledTask -TaskName $env:TEST_TASK', TEST_TASK=dispatch["task_identity"])
            elif name in ("driver-death", "wrapper-death"):
                target = heartbeat["driver_pid"] if name == "driver-death" else next(p.pid for p in descendants if p.name().lower() in ("pwsh.exe", "powershell.exe"))
                victim = next(p for p in descendants if p.pid == target)
                victim.kill()  # Only the observed, creation-bound fixture descendant.
            process.wait(timeout=45)
            _, remaining = psutil.wait_procs(descendants, timeout=15)
            assert not remaining, remaining
            assert helper["active_job_processes"](dispatch["job_name"]) == 0
            after = state.scheduler(dispatch)
            assert after["state"] == 3 and not after["instances"], after
            case = {"case": name, "dispatch": dispatch, "owner": owner, "descendants": identities,
                    "descendants_remaining": len(remaining), "scheduler_before": before, "scheduler_after": after}
            if name != "normal-success":
                assert not state.native_terminal(dispatch)
                if name in ("owner-death", "task-stop"):
                    assert not (evidence / "observer-terminal.json").exists()
                    assert not (evidence / "wrapper-exit.json").exists()
            else:
                assert state.native_terminal(dispatch)["verdict"] == "PASS"
                assert after["last_result"] == 0
            assert all(helper["sha"](args.source / p) == digest for p, digest in copied["source_hashes"].items())
            cases.append(case)
            state.atomic_save(args.output / "progress.json", cases)
            print(json.dumps({"case": name, "actual_owner_pid": owner["pid"], "descendants": len(identities), "scheduler_after": after}), flush=True)
        # Let the separately registered tasks run on their own timer, after both
        # killed owners and their dispatching shells have gone. No manual reconcile.
        deadline = time.monotonic() + 210
        while time.monotonic() < deadline:
            complete = True
            for case in cases:
                directory = Path(case["dispatch"]["state_root"])
                result = state.read(directory / "external-terminal.json") if case["case"] != "normal-success" else state.read(directory / "reconciliation.json")
                complete &= result.get("final_verdict") == "FAIL" if case["case"] != "normal-success" else result.get("status") == "NATIVE_TERMINAL_PRESENT"
            if complete:
                break
            time.sleep(1)
        else:
            raise AssertionError("independent Scheduled reconciliation did not finish")
        for case in cases:
            dispatch = case["dispatch"]
            directory = Path(dispatch["state_root"])
            if case["case"] != "normal-success":
                result = state.read(directory / "external-terminal.json")
                assert result["run_id"] == case["case"] and result["dispatch_id"] == dispatch["dispatch_id"]
                assert result["classification"] == "OWNER_OR_TASK_TERMINATED" and result["final_verdict"] == "FAIL"
                assert result["reconciler_pid"] != case["owner"]["pid"]
                assert result["owner_pid"] == case["owner"]["pid"] and result["wrapper_pid"] and result["driver_pid"]
                original = (directory / "external-terminal.json").read_bytes()
                commands = [[sys.executable, "-B", str(scripts / "owned_lifetime_state.py"), "reconcile", dispatch["dispatch_path"]]] * 2
                with ThreadPoolExecutor(2) as pool:
                    duplicates = list(pool.map(lambda command: subprocess.run(command, capture_output=True, text=True, timeout=30), commands))
                assert all(item.returncode in (0, 2) for item in duplicates) and any(item.returncode == 0 for item in duplicates), duplicates
                assert state.reconcile(dispatch) == result
                assert original == (directory / "external-terminal.json").read_bytes()
                case["external_terminal"] = result
            else:
                assert not (directory / "external-terminal.json").exists()
            case["result"] = "PASS"
        missing = state.scheduler({**cases[0]["dispatch"], "task_identity": cases[0]["dispatch"]["task_identity"] + "-missing"})
        assert missing["state"] == "MISSING", missing
        state.atomic_save(args.output / "summary.json", {"result": "PASS", "cases": cases})
        print(json.dumps({"result": "PASS", "cases": len(cases)}), flush=True)
    finally:
        for name in tasks:
            powershell('Stop-ScheduledTask -TaskName $env:TEST_TASK -ErrorAction SilentlyContinue; Unregister-ScheduledTask -TaskName $env:TEST_TASK -Confirm:$false', TEST_TASK=name)


if __name__ == "__main__":
    integration() if "--integration" in sys.argv else unittest.main()

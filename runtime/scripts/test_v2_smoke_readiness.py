"""Disposable filesystem regressions only; owner dispatch is always mocked."""
import json
import io
from contextlib import redirect_stdout
import os
from pathlib import Path
import shutil
import stat
import tempfile
import sys
import unittest
from unittest.mock import patch

import v2_smoke_readiness as r


class ReadinessTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="qr-", dir=os.environ.get("RUNTIME_TEST_TEMP"))
        self.addCleanup(self.temp.cleanup)
        self.anchor = Path(self.temp.name).resolve()
        self.logs = self.anchor / "logs"
        self.logs.mkdir()
        self.root = self.anchor / "b" / "s-0123456789abcdef"
        self.q = self.anchor / "q" / "attempt"
        self.m = dict(mode="v2-capture", duration_ms=14_400_000, run_id=self.root.name,
                      authority_anchor=str(self.anchor), smoke_base=str(self.root.parent),
                      run_root=str(self.root), qualification_root=str(self.q), evidence_root=str(self.q / "owner"),
                      node=shutil.which("node") or "node", powershell="NEVER_LAUNCH")
        self.admission = patch.object(r, "admit", return_value={"result": "PASS"}).start()
        self.addCleanup(patch.stopall)
        patch.object(r, "capacity_floor", return_value=1).start()
        self.owner = patch.object(r, "dispatch_owner", side_effect=AssertionError("unexpected owner startup")).start()

    def reject(self, reason, manifest=None, **kwargs):
        with self.assertRaises(r.Rejected) as caught:
            r.perform(manifest or self.m, self.logs, **kwargs)
        self.assertEqual(caught.exception.reason, reason)
        self.owner.assert_not_called()
        self.assertFalse(self.root.exists())
        for name in ("init.json", "v2-run-contract.json", "v2-run-certificate.json", "trade-state", "l2-state", "raw-data", "l2-data"):
            self.assertFalse((self.root / name).exists())
        records = [json.loads(p.read_text()) for p in self.logs.glob("launch-rejected-*.json")]
        self.assertEqual(records[-1]["classification"], "LAUNCH_REJECTED")
        self.assertEqual(records[-1]["reason"], reason)
        self.assertFalse(records[-1]["acquisition_started"])

    def test_existing_base_is_idempotent_preserves_contents_and_removes_probe(self):
        self.root.parent.mkdir()
        sentinel = self.root.parent / "keep"
        sentinel.write_bytes(b"original")
        for _ in range(2):
            self.assertTrue(r.readiness(self.m)["run_leaf_absent"])
        self.assertEqual(sentinel.read_bytes(), b"original")
        self.assertEqual(list(self.root.parent.iterdir()), [sentinel])

    def test_missing_nested_approved_base_only_creates_parents(self):
        self.m["smoke_base"] = str(self.anchor / "nested" / "base")
        self.m["run_root"] = str(Path(self.m["smoke_base"]) / "more" / self.root.name)
        r.readiness(self.m)
        self.assertTrue(Path(self.m["run_root"]).parent.is_dir())
        self.assertFalse(Path(self.m["run_root"]).exists())
        self.assertFalse(self.q.exists())
        self.assertFalse((self.anchor / "unapproved").exists())

    def test_missing_anchor_is_never_created(self):
        self.m["authority_anchor"] = str(self.anchor / "missing")
        self.reject("ROOT_PARENT_UNAVAILABLE")
        self.assertFalse(Path(self.m["authority_anchor"]).exists())

    def test_file_directory_collision(self):
        self.root.parent.write_bytes(b"keep")
        self.reject("ROOT_COLLISION")
        self.assertEqual(self.root.parent.read_bytes(), b"keep")
        self.admission.assert_not_called()

    def test_create_permission_failure_no_fallback(self):
        with patch.object(Path, "mkdir", side_effect=PermissionError("denied")):
            self.reject("ROOT_PERMISSION_DENIED")
        self.assertFalse(self.root.parent.exists())

    def test_write_permission_failure_no_fallback(self):
        with patch.object(r.tempfile, "mkstemp", side_effect=PermissionError("denied")):
            self.reject("ROOT_PERMISSION_DENIED")
        self.assertEqual(list(self.root.parent.iterdir()), [])
        self.assertFalse(self.q.exists())

    def test_capacity_failure_after_cleaned_write_probe(self):
        with patch.object(r.shutil, "disk_usage", return_value=type("Usage", (), {"free": 0})()):
            self.reject("ROOT_CAPACITY_FAILED")
        self.assertEqual(list(self.root.parent.iterdir()), [])

    def test_outside_anchor_not_string_prefix(self):
        self.m["smoke_base"] = str(self.anchor.with_name(self.anchor.name + "-outside"))
        self.reject("ROOT_CONTAINMENT_FAILED")
        self.admission.assert_not_called()
        self.assertFalse(Path(self.m["smoke_base"]).exists())

    def test_traversal_escape(self):
        self.m["smoke_base"] = str(self.anchor / ".." / "escape")
        self.reject("ROOT_CONTAINMENT_FAILED")
        self.admission.assert_not_called()

    def test_run_root_traversal_is_diagnosed(self):
        self.m["run_root"] = str(self.anchor / ".." / self.root.name)
        self.reject("ROOT_CONTAINMENT_FAILED")

    def test_post_creation_replacement_is_revalidated(self):
        original = r.writable
        def replace(parent):
            original(parent)
            if parent == self.root.parent:
                parent.rmdir()
                parent.write_bytes(b"concurrent replacement")
        with patch.object(r, "writable", side_effect=replace):
            self.reject("ROOT_COLLISION")
        self.assertEqual(self.root.parent.read_bytes(), b"concurrent replacement")

    def test_evidence_escape_and_overlap(self):
        for evidence in (self.anchor.parent / "escape", self.root / "evidence"):
            with self.subTest(evidence=evidence):
                candidate = {**self.m, "qualification_root": str(evidence), "evidence_root": str(evidence / "owner")}
                self.reject("ROOT_CONTAINMENT_FAILED", candidate)

    def test_symlink_escape(self):
        with tempfile.TemporaryDirectory() as outside:
            try:
                self.root.parent.symlink_to(outside, target_is_directory=True)
            except OSError as error:
                self.skipTest(f"host denies symlink creation: {error}")
            self.addCleanup(self.root.parent.unlink)
            self.reject("ROOT_CONTAINMENT_FAILED")
            self.assertEqual(list(Path(outside).iterdir()), [])

    @unittest.skipUnless(os.name == "nt", "Windows junction fixture")
    def test_windows_junction_escape(self):
        import _winapi
        with tempfile.TemporaryDirectory() as outside:
            _winapi.CreateJunction(outside, str(self.root.parent))
            try:
                self.reject("ROOT_CONTAINMENT_FAILED")
                self.assertEqual(list(Path(outside).iterdir()), [])
            finally:
                self.root.parent.rmdir()  # Remove the junction itself, never its target.

    def test_detected_reparse_flag_is_rejected(self):
        original = Path.lstat
        def observed(path, *args, **kwargs):
            if path == self.root.parent:
                return type("Info", (), {"st_mode": stat.S_IFDIR, "st_file_attributes": 0x400})()
            return original(path, *args, **kwargs)
        with patch.object(Path, "lstat", observed):
            self.reject("ROOT_CONTAINMENT_FAILED")

    def test_existing_final_root_is_preserved(self):
        self.root.mkdir(parents=True)
        keep = self.root / "keep"
        keep.write_bytes(b"immutable")
        with self.assertRaisesRegex(r.Rejected, "single-use"):
            r.perform(self.m, self.logs)
        self.assertEqual(keep.read_bytes(), b"immutable")
        self.owner.assert_not_called()

    def test_leaf_created_between_prechecks_is_rejected(self):
        def race(_):
            self.root.mkdir(parents=True)
            (self.root / "keep").write_bytes(b"other creator")
            return {"result": "PASS"}
        self.admission.side_effect = race
        with self.assertRaises(r.Rejected) as caught:
            r.perform(self.m, self.logs)
        self.assertEqual(caught.exception.reason, "ROOT_COLLISION")
        self.assertEqual((self.root / "keep").read_bytes(), b"other creator")
        self.owner.assert_not_called()
        self.assertFalse(self.q.exists())

    def test_admission_rejection_precedes_parent_creation(self):
        self.admission.side_effect = r.Rejected("PATH_BUDGET_EXCEEDED", "unsafe")
        self.reject("PATH_BUDGET_EXCEEDED")
        self.assertFalse(self.root.parent.exists())
        self.assertFalse(self.q.parent.exists())

    def test_prepare_freezes_only_operational_evidence(self):
        result = r.perform(self.m, self.logs)
        self.assertEqual(json.loads(Path(result["manifest"]).read_text()), self.m)
        self.assertTrue(Path(result["root_freeze"]).is_file())
        self.assertFalse(self.root.exists())
        self.assertFalse((self.q / "owner").exists())
        self.owner.assert_not_called()

    @unittest.skipUnless(os.name == "nt", "existing Scheduler adapter is Windows-only")
    def test_ordering_and_dispatch_recheck(self):
        result = r.perform(self.m, self.logs)
        order = []
        ready = r.readiness
        def readiness(manifest):
            report = ready(manifest)
            order.append("ready")
            return report
        def owner(manifest, output):
            self.assertEqual(order, ["ready"])
            self.assertTrue(self.root.parent.is_dir())
            self.assertFalse(self.root.exists())
            self.assertEqual(output, Path(result["manifest"]))
            order.append("owner")  # Test stops at owner boundary; no factual worker.
        self.owner.side_effect = owner
        with patch.object(r, "readiness", readiness):
            r.perform(self.m, self.logs, dispatch=True, manifest_path=result["manifest"])
        self.assertEqual(order, ["ready", "owner"])

    @unittest.skipUnless(os.name == "nt", "existing Scheduler adapter is Windows-only")
    def test_dispatch_cli_preserves_single_owner_document(self):
        prepared = r.perform(self.m, self.logs)
        self.owner.side_effect = lambda *_: print(json.dumps({"task": "OFFLINE_OWNER_STUB"}))
        output = io.StringIO()
        with patch.object(sys, "argv", ["readiness", "dispatch", prepared["manifest"], "--diagnostics", str(self.logs)]), redirect_stdout(output):
            r.main()
        self.assertEqual(json.loads(output.getvalue()), {"task": "OFFLINE_OWNER_STUB"})
        self.assertFalse(self.root.exists())

    def test_changed_manifest_freeze_rejects_before_owner(self):
        result = r.perform(self.m, self.logs)
        Path(result["manifest"]).write_text(json.dumps({**self.m, "duration_ms": 1}))
        self.reject("ROOT_CONFIG_INVALID", dispatch=True, manifest_path=result["manifest"])

    def test_changed_source_freeze_rejects_before_owner(self):
        result = r.perform(self.m, self.logs)
        with patch.object(r, "source_snapshot", return_value={}):
            self.reject("ROOT_CONFIG_INVALID", dispatch=True, manifest_path=result["manifest"])

    def test_missing_path_field_persists_rejection(self):
        del self.m["run_root"]
        self.reject("ROOT_CONFIG_INVALID")

    @unittest.skipUnless(os.name == "posix", "native POSIX symlink fixture")
    def test_symlink_loop_is_diagnosed(self):
        self.root.parent.symlink_to(self.root.parent, target_is_directory=True)
        self.addCleanup(self.root.parent.unlink)
        self.reject("ROOT_CONTAINMENT_FAILED")

    @unittest.skipUnless(os.name == "posix", "native POSIX symlink fixture")
    def test_operational_directory_revalidated_before_publication(self):
        original = Path.mkdir
        with tempfile.TemporaryDirectory() as outside:
            def replaced(path, *args, **kwargs):
                if path == self.q:
                    path.symlink_to(outside, target_is_directory=True)
                else:
                    original(path, *args, **kwargs)
            with patch.object(Path, "mkdir", replaced):
                self.reject("ROOT_CONTAINMENT_FAILED")
            self.assertEqual(list(Path(outside).iterdir()), [])
            self.q.unlink()

    @unittest.skipUnless(os.name == "nt", "Windows admission integration")
    def test_real_windows_unsafe_path_rejected_before_creation(self):
        patch.stopall()
        self.owner = patch.object(r, "dispatch_owner").start()
        self.m["smoke_base"] = str(self.anchor / ("x" * 140))
        self.m["run_root"] = str(Path(self.m["smoke_base"]) / self.root.name)
        self.reject("PATH_BUDGET_EXCEEDED")
        self.assertFalse(Path(self.m["smoke_base"]).exists())

    @unittest.skipUnless(os.name == "nt", "Windows admission integration")
    def test_real_short_windows_root_admitted_read_only(self):
        patch.stopall()
        # Exact approved pattern, admission only: no creation at this location.
        m = {**self.m, "run_root": str(Path(self.anchor.anchor) / "microstructure" / "v2-smoke" / self.root.name)}
        self.assertEqual(r.admit(m)["result"], "PASS")

    @unittest.skipUnless(os.name == "posix", "native POSIX filesystem regression")
    def test_native_posix_deep_paths_no_windows_limit(self):
        self.m["smoke_base"] = str(self.anchor / ("x" * 150) / ("y" * 150))
        self.m["run_root"] = str(Path(self.m["smoke_base"]) / self.root.name)
        # Exercise the existing host-aware path adapter without Windows runtimes.
        import runpy
        adapter = runpy.run_path(str(r.REPO / "backtest/discovery/data/capture_paths.py"))
        def admission(m):
            return adapter["admit"](dict(roots=dict(dataset=m["run_root"], state=m["run_root"], run=m["run_root"]),
                                         run_id=m["run_id"], dataset_suffix=f'l2-data/{m["run_id"]}/parquet',
                                         venues=["binance", "okx"], symbols=["BTCUSDT", "ETHUSDT"]))
        self.admission.side_effect = admission
        report = r.readiness(self.m)
        self.assertEqual(report["path_admission"]["result"], "PASS")
        self.assertTrue(Path(self.m["run_root"]).parent.is_dir())
        self.assertFalse(Path(self.m["run_root"]).exists())
        self.assertGreater(len(self.m["run_root"]), 259)


if __name__ == "__main__":
    unittest.main()

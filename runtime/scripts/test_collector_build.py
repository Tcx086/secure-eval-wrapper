"""Offline build receipt integrity and actual compiled module/worker loading."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import collector_build as build


class BuildTests(unittest.TestCase):
    def test_receipt_binds_commit_locks_artifacts_and_dirty_source(self):
        with tempfile.TemporaryDirectory() as temporary, patch.object(build, "git", side_effect=lambda root, *args: "a" * 40 if args[0] == "rev-parse" else ""):
            root = Path(temporary)
            for name in (*build.ENTRYPOINTS, *build.LOCKS):
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("{}")
            receipt = build.identity(root)
            (root / "runtime/dist/collector-build.json").write_text(json.dumps(receipt))
            self.assertEqual(build.verify(root, "a" * 40), receipt)
            with self.assertRaisesRegex(ValueError, "mismatch"):
                build.verify(root, "b" * 40)
            for name in (*build.ENTRYPOINTS, *build.LOCKS):
                path = root / name
                path.write_text("changed")
                with self.subTest(name=name), self.assertRaisesRegex(ValueError, "mismatch"):
                    build.verify(root)
                path.write_text("{}")
            with patch.object(build, "git", side_effect=lambda root, *args: "a" * 40 if args[0] == "rev-parse" else "source changed"), self.assertRaisesRegex(ValueError, "mismatch"):
                build.verify(root)
            extra = root / "runtime/dist/stale.js"
            extra.write_text("stale")
            with self.assertRaisesRegex(ValueError, "mismatch"):
                build.verify(root)
            extra.unlink()
            (root / build.ENTRYPOINTS[0]).unlink()
            with self.assertRaisesRegex(ValueError, "missing compiled"):
                build.verify(root)

    def test_compiled_paths_and_workers_load_without_typescript(self):
        node = shutil.which("node")
        source = "import {compiled,repoRoot,workstationWorkerArgs} from './runtime/dist/src/production-paths.js'; console.log(JSON.stringify({compiled,repoRoot,args:workstationWorkerArgs('workstation','l2-production-worker-cli')}));"
        result = subprocess.run([node, "--input-type=module", "-e", source], cwd=build.REPO, capture_output=True, text=True, check=True)
        paths = json.loads(result.stdout)
        self.assertTrue(paths["compiled"])
        self.assertEqual(Path(paths["repoRoot"]).resolve(), build.REPO.resolve())
        self.assertEqual(paths["args"], [str(Path("workstation/dist/l2-production-worker-cli.mjs"))])
        # Invalid input must reach CLI validation without opening exchange sockets.
        for name in build.ENTRYPOINTS:
            result = subprocess.run([node, str(build.REPO / name), "--invalid-build-probe"], cwd=build.REPO,
                                    capture_output=True, text=True, timeout=15)
            self.assertNotEqual(result.returncode, 0, name)
            self.assertNotRegex(result.stderr, "ERR_MODULE_NOT_FOUND|ERR_UNKNOWN_FILE_EXTENSION|Cannot find module")
            self.assertTrue(result.stderr, name)


if __name__ == "__main__":
    unittest.main()

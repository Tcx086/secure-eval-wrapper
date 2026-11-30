import json
import tempfile
import unittest
import subprocess
from unittest.mock import patch
from pathlib import Path
from configure import ROOT, configure


class ConfigurationTest(unittest.TestCase):
    def test_rejects_tampered_source_profile_before_writing(self):
        original = json.loads((ROOT / "runtime/config/research-first-capture-v2.json").read_text())
        original["disk"]["minimum_free_bytes"] = 1
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "profile.json"
            with patch("configure.json.loads", return_value=original):
                with self.assertRaisesRegex(ValueError, "identity mismatch"):
                    configure(Path(directory) / "data", target)
            self.assertFalse(target.exists())

    def test_generated_profiles_pass_native_validators(self):
        with tempfile.TemporaryDirectory() as directory:
            for profile, module, loader in (("trades", "config", "loadConfig"), ("l2", "l2-config", "loadL2Config")):
                target = Path(directory) / (profile + ".json")
                configure(Path(directory) / "data", target, profile_name=profile)
                code = f"import {{ {loader} }} from './runtime/src/{module}.ts'; {loader}(process.argv[1]).catch(e=>{{console.error(e);process.exitCode=1}})"
                subprocess.run(["node", str(ROOT / "runtime/node_modules/tsx/dist/cli.mjs"), "--eval", code, str(target)], cwd=ROOT, check=True, capture_output=True)

    def test_relocation_preserves_safety_and_never_overwrites(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "capture.json"
            configure(Path(directory) / "data", target)
            value = json.loads(target.read_text(encoding="utf-8"))
            original = json.loads((ROOT / "runtime/config/research-first-capture-v2.json").read_text())
            for key in original.keys() - {"paths", "config_identity"}:
                self.assertEqual(original[key], value[key])
            self.assertFalse((Path(directory) / "data").exists())
            with self.assertRaises(FileExistsError):
                configure(Path(directory) / "data", target)

    def test_rejects_data_inside_checkout(self):
        with self.assertRaises(ValueError):
            configure(ROOT / "data", ROOT / "local/capture.json")


if __name__ == "__main__":
    unittest.main()

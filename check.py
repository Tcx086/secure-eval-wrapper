"""Run the portable offline acceptance suite; no exchange connections."""
import argparse
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parent


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--temp-root", type=Path, help="Short writable external directory, recommended on Windows")
    parser.add_argument("--full", action="store_true", help="Include the full Python research regression suite")
    args = parser.parse_args()
    parent = (args.temp_root or Path(tempfile.gettempdir())).resolve()
    if parent == ROOT or ROOT in parent.parents:
        parser.error("Keep temporary artifacts outside the source checkout")
    parent.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ, TEMP=str(parent), TMP=str(parent), TMPDIR=str(parent), RUNTIME_TEST_PYTHON=sys.executable, MICROSTRUCTURE_PYTHON=sys.executable, PYTHONPATH=str(ROOT))
    npm = shutil.which("npm.cmd" if os.name == "nt" else "npm")
    if not npm:
        parser.error("Install Node.js 22.23.2 and npm first")
    python_tests = ["backtest/tests"] if args.full else [f"backtest/tests/{name}" for name in ("test_microstructure_data.py", "test_active_part_index.py", "test_event_replay.py", "test_replay_boundary_causality.py", "test_l2_persistence.py", "test_v2_preparation.py", "test_personal_trust.py")]
    with tempfile.TemporaryDirectory(prefix="ms-", dir=parent) as temporary:
        commands = [
            [sys.executable, "-m", "unittest", "test_configure", "test_demo", "-v"],
            [sys.executable, "scripts/public_boundary.py"],
            [sys.executable, "scripts/check_docs.py"],
            [npm, "run", "build", "--prefix", "runtime"],
            [npm, "run", "build", "--prefix", "workstation"],
            [sys.executable, "-m", "pytest", *python_tests, "-q", "--basetemp", str(Path(temporary) / "p")],
            [npm, "test", "--prefix", "runtime"],
            [npm, "test", "--prefix", "workstation"],
            [npm, "test", "--prefix", "dashboard"],
            [shutil.which("node"), "--test", "runtime/market-detail/market-detail.test.mjs"],
            [sys.executable, "-m", "pytest", "backtest/tests/test_data_access.py", "backtest/tests/test_market_detail.py", "backtest/tests/test_execution_boundaries.py", "backtest/tests/test_offline_workflow.py", "-q", "--basetemp", str(Path(temporary) / "extra")],
        ]
        for command in commands:
            print("Checking:", " ".join(command), flush=True)
            result = subprocess.run(command, cwd=ROOT, env=env)
            if result.returncode:
                return result.returncode
    print("Offline acceptance passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

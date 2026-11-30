"""Create a local capture profile without changing source profiles or starting capture."""
import argparse
import hashlib
import json
from pathlib import Path
import shutil
import sys

ROOT = Path(__file__).resolve().parent


def identity(profile):
    semantic = {key: value for key, value in profile.items() if key != "config_identity"}
    canonical = json.dumps(semantic, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return "config:" + hashlib.sha256(canonical.encode()).hexdigest()


def configure(data_root, output, node=None, profile_name="trades"):
    data_root = Path(data_root).resolve()
    output = Path(output).resolve()
    if data_root == ROOT or ROOT in data_root.parents:
        raise ValueError("Choose a data root outside the source checkout")
    executable = shutil.which(node or "node")
    if not executable:
        raise ValueError("Node.js must be installed or supplied with --node")
    templates = {"trades": "research-first-capture-v2.json", "l2": "l2-research-capture-v1.json"}
    profile = json.loads((ROOT / "runtime/config" / templates[profile_name]).read_text(encoding="utf-8"))
    if profile.get("config_identity") != identity(profile):
        raise ValueError("Source capture profile identity mismatch")
    profile["paths"] = {
        "database_root": str(data_root / "database"),
        "state_root": str(data_root / "runtime-state"),
        "backtest_root": str(ROOT / "backtest"),
        "workstation_root": str(ROOT / "workstation"),
        "node_path": str(Path(executable).resolve()),
        "python_path": sys.executable,
    }
    if profile_name == "l2":
        del profile["paths"]["database_root"]
        profile["paths"]["state_root"] = str(data_root / "l2")
        profile["paths"]["dataset_root"] = str(data_root / "l2")
    profile["config_identity"] = identity(profile)
    output.parent.mkdir(parents=True, exist_ok=True)
    # Exclusive creation protects a profile already bound to a capture.
    with output.open("x", encoding="utf-8") as handle:
        json.dump(profile, handle, indent=2, ensure_ascii=False)
        handle.write("\n")
    return output


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-root", required=True)
    parser.add_argument("--output", default=str(ROOT / "local/capture.json"))
    parser.add_argument("--node")
    parser.add_argument("--profile", choices=("trades", "l2"), default="trades")
    args = parser.parse_args()
    print(configure(args.data_root, args.output, args.node, args.profile))

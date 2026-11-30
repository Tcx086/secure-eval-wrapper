"""Resume an existing metadata fixture in separate bounded child invocations."""
import argparse
import contextlib
import json
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

from . import l2_persistence as p
from .active_part_index import ActivePartIndex, INDEX_PATH
from .active_part_rebuild import REBUILD_PATH


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--report", type=Path, required=True)
    parser.add_argument("--stop-after", type=int)
    parser.add_argument("--oracle", action="store_true")
    args = parser.parse_args()
    report = {"root": str(args.root), "mode": "RESUMABLE_CHUNKED", "invocations": [], "complete": False}
    if args.report.exists():
        report = json.loads(args.report.read_text())
    started = time.perf_counter()
    while not report["complete"]:
        child = subprocess.run([sys.executable, "-m", "backtest.discovery.data.active_part_rebuild",
                                "--root", str(args.root), "--batch-size", "5000", "--max-batches", "20",
                                "--readers", "8"], capture_output=True, text=True)
        if child.returncode:
            report["error"] = child.stderr
            args.report.write_text(json.dumps(report, indent=2))
            raise RuntimeError(child.stderr)
        invocation = json.loads(child.stdout)
        report["invocations"].append(invocation)
        report["complete"] = invocation["complete"]
        path = args.root / (INDEX_PATH if report["complete"] else REBUILD_PATH)
        with contextlib.closing(sqlite3.connect(path)) as db:
            report["processed_markers"] = db.execute("SELECT count(*) FROM markers").fetchone()[0]
            report["remaining_markers"] = db.execute("SELECT count(*) FROM queue").fetchone()[0]
        report["db_bytes"] = path.stat().st_size
        report["peak_rss_bytes"] = max(i["peak_rss_bytes"] for i in report["invocations"])
        report["total_wall_seconds"] = sum(i["wall_seconds"] for i in report["invocations"])
        report["max_invocation_seconds"] = max(i["wall_seconds"] for i in report["invocations"])
        report["projected_total_seconds"] = report["total_wall_seconds"] * (report["processed_markers"] + report["remaining_markers"]) / report["processed_markers"]
        args.report.write_text(json.dumps(report, indent=2))
        print(json.dumps({k: v for k, v in report.items() if k != "invocations"}), flush=True)
        assert report["peak_rss_bytes"] < 2 * 1024**3
        if args.stop_after and report["processed_markers"] >= args.stop_after and not report["complete"]:
            break
    if report["complete"]:
        with contextlib.closing(ActivePartIndex(args.root)) as index:
            active, descriptors = index.active()
            report["warm"] = index.metrics
        if args.oracle:
            expected, nodes = p._resolve_compaction_lineage(args.root)
            expected_descriptors = {path: nodes[path] for path in expected}
        else:
            # This generator has independent 1024-source groups, no later generations.
            expected_descriptors = {}
            for marker in (args.root / "compaction/commits").glob("*.json"):
                item = json.loads(marker.read_text())["output"]
                expected_descriptors[args.root / item["relative_path"]] = item
            for marker in (args.root / "commits").glob("incremental-*.json"):
                for item in json.loads(marker.read_text())["files"]:
                    expected_descriptors[args.root / item["relative_path"]] = item
            expected = set(expected_descriptors)
        report["active_parts"] = len(active)
        report["active_path_mismatches"] = len(active ^ expected)
        report["descriptor_mismatches"] = sum(descriptors.get(path) != item for path, item in expected_descriptors.items())
        args.report.write_text(json.dumps(report, indent=2))
        assert active == expected and descriptors == expected_descriptors
    print(f"benchmark returned after {time.perf_counter() - started:.1f}s", flush=True)


if __name__ == "__main__":
    main()

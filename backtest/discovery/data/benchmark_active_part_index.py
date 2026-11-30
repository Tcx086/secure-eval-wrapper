"""Offline metadata benchmark; never writes to a supplied forensic specimen."""
import argparse
import contextlib
import json
import os
import shutil
import time
from pathlib import Path

from . import l2_persistence as p
from .active_part_index import ActivePartIndex, INDEX_PATH, notify


def timed(operation):
    start = time.perf_counter()
    result = operation()
    return result, (time.perf_counter() - start) * 1000


def fixture(root, count):
    """One retired part per marker, 1024 sources per bounded replacement."""
    commits = root / "commits"
    compact = root / "compaction/commits"
    commits.mkdir(parents=True)
    compact.mkdir(parents=True)
    (root / "l2/schema_v1/venue=okx/symbol=BTCUSDT").mkdir(parents=True)
    sources = []
    for number in range(count):
        descriptor = {"relative_path": f"l2/schema_v1/venue=okx/symbol=BTCUSDT/part-{number:09}.parquet",
                      "dataset": "frames", "row_count": 1, "byte_size": 100, "sha256": "0" * 64}
        (commits / f"{number:09}.json").write_text(json.dumps({"files": [descriptor]}))
        sources.append(descriptor["relative_path"])
        if len(sources) == 1024 or number == count - 1:
            output = {**descriptor, "relative_path": f"l2/schema_v1/venue=okx/symbol=BTCUSDT/compact-{number:09}.parquet",
                      "row_count": len(sources), "byte_size": len(sources) * 100}
            marker = {"schema_version": p.COMPACTION_VERSION, "dataset": "frames", "sources": sources, "output": output}
            (compact / f"{number:09}.json").write_text(json.dumps(marker))
            sources = []


def benchmark(root):
    result = {"root": str(root)}
    index, elapsed = timed(lambda: ActivePartIndex(root))
    result["cold"] = {**index.metrics, "wall_ms": elapsed, **p._process_metrics()}
    index.close()
    print(json.dumps({"stage": "cold_complete", "metrics": result["cold"]}), flush=True)
    result["oracle_timing"] = {}
    active, nodes = p._resolve_compaction_lineage(root, timing=result["oracle_timing"])
    result["full_resolver_active"] = len(active)
    print(json.dumps({"stage": "oracle_complete", "active": len(active), "timing": result["oracle_timing"]}), flush=True)
    result["warm"] = []
    for _ in range(3):
        index, elapsed = timed(lambda: ActivePartIndex(root))
        with contextlib.closing(index):
            (indexed, descriptors), load_ms = timed(index.active)
            assert indexed == active and descriptors == {path: nodes[path] for path in active}
            result["warm"].append({**index.metrics, "wall_ms": elapsed, "active_set_load_ms": load_ms})
    result["active_path_mismatches"] = result["descriptor_mismatches"] = 0
    del nodes, active
    for number in range(100):
        descriptor = {"relative_path": f"l2/schema_v1/venue=okx/symbol=BTCUSDT/part-incremental-{number}.parquet",
                      "dataset": "frames", "row_count": 500, "byte_size": 50000, "sha256": "1" * 64}
        marker = root / "commits" / f"incremental-{number}.json"
        marker.write_text(json.dumps({"files": [descriptor]}))
        notify(root, marker)
    with contextlib.closing(ActivePartIndex(root)) as index:
        result["incremental_100"] = index.metrics
        assert index.metrics["new_marker_count"] == 100 and index.metrics["old_markers_reparsed"] == 0
    with contextlib.closing(ActivePartIndex(root, reconcile=True)) as index:
        result["reconciliation"] = index.metrics
    result["index_file_bytes"] = (root / INDEX_PATH).stat().st_size
    result["process"] = p._process_metrics()
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--specimen", type=Path)
    parser.add_argument("--markers", type=int)
    parser.add_argument("--report", type=Path, required=True)
    parser.add_argument("--max-rss-mib", type=int, default=6144)
    args = parser.parse_args()
    if args.root.exists():
        raise ValueError("benchmark requires a fresh isolated root")
    if args.max_rss_mib <= 0:
        raise ValueError("positive benchmark memory limit required")
    if shutil.disk_usage(args.root.parent).free < 50 * 1024**3:
        raise ValueError("benchmark requires at least 50 GiB free disk")
    original_within = p._within
    calls = 0

    def memory_bounded_within(root, relative):
        nonlocal calls
        calls += 1
        if calls % 1024 == 0 and p._process_metrics()["rss_bytes"] > args.max_rss_mib * 1024**2:
            raise MemoryError("COLD_RECOVERY_PATH exceeded benchmark RSS budget")
        return original_within(root, relative)

    if args.specimen:
        for directory in ("commits", "compaction/commits"):
            shutil.copytree(args.specimen / directory, args.root / directory)
        # Preserve existing directory ancestry for realistic Windows path resolution.
        for directory, children, _ in os.walk(args.specimen):
            relative = Path(directory).relative_to(args.specimen)
            if relative.parts and relative.parts[0] in {"commits", "compaction"}:
                children[:] = []
                continue
            (args.root / relative).mkdir(parents=True, exist_ok=True)
    elif args.markers:
        fixture(args.root, args.markers)
    else:
        raise ValueError("supply --specimen or --markers")
    print("metadata fixture ready", flush=True)
    p._within = memory_bounded_within
    try:
        result = benchmark(args.root)
    except MemoryError as error:
        result = {"error": str(error), "process": p._process_metrics(), "max_rss_mib": args.max_rss_mib}
        args.report.write_text(json.dumps(result, indent=2))
        raise
    finally:
        p._within = original_within
    args.report.write_text(json.dumps(result, indent=2))
    print(json.dumps(result), flush=True)


if __name__ == "__main__":
    main()

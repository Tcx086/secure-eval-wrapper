from __future__ import annotations

import argparse
import ctypes
import gc
import json
import os
import sys
import tracemalloc
from pathlib import Path


POINTS = (0, 1_000, 5_000, 10_000, 20_000, 40_000, 80_000)


def rss() -> int:
    if os.name != "nt":
        return int(Path("/proc/self/statm").read_text().split()[1]) * os.sysconf("SC_PAGE_SIZE")
    from ctypes import wintypes
    class Counters(ctypes.Structure):
        _fields_ = [("cb", wintypes.DWORD), ("faults", wintypes.DWORD), ("peak", ctypes.c_size_t), ("rss", ctypes.c_size_t)] + [(f"unused{i}", ctypes.c_size_t) for i in range(6)]
    value = Counters(); value.cb = ctypes.sizeof(value)
    current = ctypes.WinDLL("kernel32").GetCurrentProcess
    current.argtypes = []; current.restype = wintypes.HANDLE
    memory = ctypes.WinDLL("psapi").GetProcessMemoryInfo
    memory.argtypes = [wintypes.HANDLE, ctypes.POINTER(Counters), wintypes.DWORD]; memory.restype = wintypes.BOOL
    if not memory(current(), ctypes.byref(value), value.cb):
        raise OSError("GetProcessMemoryInfo failed")
    return value.rss


def slope(rows: list[dict[str, int]], field: str) -> float:
    xs = [row["entries"] for row in rows[1:]]; ys = [row[field] for row in rows[1:]]
    xbar = sum(xs) / len(xs); ybar = sum(ys) / len(ys)
    return sum((x - xbar) * (y - ybar) for x, y in zip(xs, ys, strict=True)) / sum((x - xbar) ** 2 for x in xs)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    index: dict[str, Path] = {}
    tracemalloc.start()
    rows = []
    for target in POINTS:
        for value in range(len(index), target):
            digest = f"{value:064x}"
            index[f"l2-batch:{digest}"] = Path("runtime-state") / "l2" / "commits" / f"group-{digest}.json"
        current, peak = tracemalloc.get_traced_memory()
        estimated = sys.getsizeof(index) + sum(sys.getsizeof(key) + sys.getsizeof(path) + sys.getsizeof(str(path)) for key, path in index.items())
        rows.append({"entries": len(index), "rss_bytes": rss(), "tracemalloc_current_bytes": current, "tracemalloc_peak_bytes": peak,
                     "gc_tracked_objects": len(gc.get_objects()), "estimated_key_value_retained_bytes": estimated})
    result = {"schema_version": "commit-index-memory-v1", "key_shape": "l2-batch:<64 hex>", "points": rows,
              "rss_bytes_per_entry": slope(rows, "rss_bytes"), "python_tracked_bytes_per_entry": slope(rows, "tracemalloc_current_bytes")}
    args.output.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(result))


if __name__ == "__main__":
    main()

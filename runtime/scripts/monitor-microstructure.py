"""Run-local 10s process telemetry. Requires the workstation's installed psutil."""
import argparse
import json
import os
import sys
import time
from pathlib import Path

import psutil


def sample(pid: int) -> list[dict]:
    try:
        parent = psutil.Process(pid)
        processes = [parent, *parent.children(recursive=True)]
    except psutil.NoSuchProcess:
        return []
    result = []
    for process in processes:
        try:
            with process.oneshot():
                memory = process.memory_info()
                result.append({"pid": process.pid, "parent_pid": process.ppid(), "created": process.create_time(),
                               "name": process.name(), "command": process.cmdline(), "rss_bytes": memory.rss,
                               "peak_rss_bytes": getattr(memory, "peak_wset", None),
                               "cpu_seconds": sum(process.cpu_times()[:2]), "io": process.io_counters()._asdict()})
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    return result


if __name__ == "__main__":
    if sys.argv[1:] == ["--self-test"]:
        assert any(row["pid"] == os.getpid() and row["rss_bytes"] > 0 for row in sample(os.getpid()))
        raise SystemExit(0)
    parser = argparse.ArgumentParser()
    parser.add_argument("root", type=Path)
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()
    deadline = time.monotonic() + 25_200
    while not (args.root / "driver-pid.json").exists():
        if time.monotonic() >= deadline:
            raise SystemExit("driver did not start")
        time.sleep(.5)
    pid = json.loads((args.root / "driver-pid.json").read_text())["pid"]
    with (args.root / "process-telemetry.jsonl").open("a") as output:
        while time.monotonic() < deadline:
            processes = sample(pid)
            output.write(json.dumps({"at": time.time() * 1000, "processes": processes}) + "\n")
            output.flush()
            if not processes or args.once:
                break
            time.sleep(10)

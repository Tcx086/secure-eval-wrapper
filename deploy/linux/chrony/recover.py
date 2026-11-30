#!/usr/bin/python3
"""Bounded source-polling recovery. Never steps clocks or restarts services."""
import csv
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import re
import subprocess
import time

BACKOFF = (60, 120, 300, 600, 1800, 3600)
STATE_ROOT = Path("/var/lib/microstructure-chrony")


def command(*args):
    result = subprocess.run(args, text=True, capture_output=True, timeout=5,
                            env={**os.environ, "LC_ALL": "C", "TZ": "UTC"})
    if result.returncode and not (args[:2] == ("systemctl", "is-active") and result.stdout.strip() in ("inactive", "failed", "unknown")):
        raise ValueError("COMMAND_UNAVAILABLE:" + args[0])
    if len(result.stdout) > 32768:
        raise ValueError("DIAGNOSTIC_CAPACITY_EXCEEDED")
    return result.stdout.strip()


def observation(run=command, now=None):
    now = time.time() if now is None else now
    active = run("systemctl", "is-active", "chrony.service") == "active"
    routes = json.loads(run("ip", "-j", "route", "show", "table", "main")) + json.loads(run("ip", "-j", "-6", "route", "show", "table", "main"))
    network = any(r.get("dev") != "lo" and r.get("type", "unicast") == "unicast"
                  and r.get("dst") == "default" and "linkdown" not in r.get("flags", []) for r in routes)
    if not active:
        return dict(process_running=False, network_route_available=network, online=None, offline=None,
                    unresolved=None, fresh_observation=False, synchronized=False)
    activity = run("chronyc", "-n", "activity")
    counts = {}
    for name, pattern in (("online", r"(\d+) sources? online"), ("offline", r"(\d+) sources? offline"),
                          ("unresolved", r"(\d+) sources? with unknown address")):
        match = re.search(pattern, activity)
        if not match:
            raise ValueError("INVALID_CHRONY_ACTIVITY")
        counts[name] = int(match[1])
    tracking = dict(line.split(":", 1) for line in run("chronyc", "-n", "tracking").splitlines() if ":" in line)
    tracking = {k.strip(): v.strip() for k, v in tracking.items()}
    offset = float(tracking["System time"].split()[0])
    ref = datetime.strptime(tracking["Ref time (UTC)"], "%a %b %d %H:%M:%S %Y").replace(tzinfo=timezone.utc).timestamp()
    age = now - ref
    freshness = max(300, min(3600, 4 * float(tracking["Update interval"].split()[0])))
    if not all(math.isfinite(v) for v in (offset, age, freshness)):
        raise ValueError("INVALID_CHRONY_OBSERVATION")
    selected_fresh = False
    for row in csv.reader(run("chronyc", "-n", "-c", "sources").splitlines()):
        # CSV: mode, state, address, stratum, poll, reach, LastRx, ...
        if len(row) >= 7 and row[0] in ("^", "=") and row[1] == "*":
            selected_fresh |= 0 <= float(row[6]) <= freshness and int(row[5], 8) != 0
    synchronized = (active and selected_fresh and 0 <= age <= freshness and math.isfinite(offset)
                    and tracking.get("Leap status") == "Normal" and 1 <= int(tracking["Stratum"]) <= 15
                    and not tracking["Reference ID"].startswith("7F7F0101"))
    return dict(process_running=active, network_route_available=network, **counts, fresh_observation=selected_fresh,
                reference_age_seconds=age, synchronized=synchronized, offset_seconds=offset)


def recover(state, observed, monotonic, boot, run=command, persist=None):
    if state.get("boot") != boot:
        state = dict(boot=boot, attempts=0, next_attempt=0)
    if observed["synchronized"]:
        return dict(boot=boot, attempts=0, next_attempt=0, status="SYNCHRONIZED", observation=observed)
    result = {**state, "observation": observed, "status": "WAITING_FOR_NETWORK"}
    if not observed["process_running"]:
        result["status"] = "CHRONY_UNAVAILABLE"
    elif observed["network_route_available"]:
        result["status"] = "RETRY_EXHAUSTED" if state.get("attempts", 0) >= len(BACKOFF) else "WAITING_FOR_FRESH_SYNC"
        needs_recovery = observed["offline"] or observed["unresolved"] or not observed["fresh_observation"]
        if needs_recovery and monotonic >= state.get("next_attempt", 0):
            attempts = state.get("attempts", 0) % len(BACKOFF)
            # Persist the rate limit even if a command fails. No burst, restart,
            # makestep or config changes; chronyd keeps its existing slew policy.
            result.update(attempts=attempts + 1, next_attempt=monotonic + BACKOFF[attempts], status="POLLING_RECOVERY_REQUESTED")
            # Reserve the deadline durably before any external command. A
            # process death after a command must not permit an immediate retry.
            if persist is not None:
                persist(result)
            try:
                if observed["offline"] or observed["unresolved"]:
                    run("chronyc", "online")
                if observed["unresolved"] or not observed["fresh_observation"]:
                    run("chronyc", "refresh")
            except (OSError, ValueError, subprocess.SubprocessError) as error:
                result.update(status="RECOVERY_COMMAND_FAILED", error=type(error).__name__)
    return result


def main():
    import fcntl
    root = STATE_ROOT
    with (root / "recovery.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        file = root / "status.json"
        state = json.loads(file.read_text()) if file.exists() else {}
        boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
        def persist(result):
            result["as_of_utc"] = datetime.now(timezone.utc).isoformat()
            temporary = root / "status.json.tmp"
            with temporary.open("w") as stream:
                json.dump(result, stream, allow_nan=False); stream.flush(); os.fsync(stream.fileno())
            os.replace(temporary, file)
            directory = os.open(root, os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        try:
            result = recover(state, observation(), time.monotonic(), boot, persist=persist)
        except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
            result = {**state, "status": "OBSERVATION_UNAVAILABLE", "error": type(error).__name__}
        persist(result)
        print(json.dumps(result, allow_nan=False))


if __name__ == "__main__":
    main()

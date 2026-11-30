"""One bounded external check of an owned run; operational evidence, never data authority."""
import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
import time
import uuid

import psutil

if os.name == "nt":
    import msvcrt
else:
    import fcntl

GRACE_SECONDS = 60


def utc():
    return datetime.now(timezone.utc).isoformat()


def read(path):
    try:
        value = json.loads(Path(path).read_text(encoding="utf-8-sig"))
        return value if isinstance(value, dict) else {}
    except (FileNotFoundError, ValueError):
        return {}


def atomic_save(path, value):
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(value, handle, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        if os.name != "nt":
            directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
    finally:
        Path(temporary).unlink(missing_ok=True)


@contextmanager
def locked(state):
    with (state / "owner.lock").open("a+b") as handle:
        handle.seek(0)
        try:
            if os.name == "nt":
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield False
            return
        try:
            yield True
        finally:
            handle.seek(0)
            if os.name == "nt":
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(handle, fcntl.LOCK_UN)


def scheduler(dispatch, disable=False):
    if dispatch.get("backend") == "linux-systemd-v1":
        from linux_collector import service_snapshot
        if disable:
            raise ValueError("Linux has no reconciliation timer to disable")
        return service_snapshot(dispatch)
    # Task names are passed as data. COM distinguishes a deleted task from query failure.
    script = r'''$ErrorActionPreference='Stop'
$service=New-Object -ComObject 'Schedule.Service'
$service.Connect()
$folder=$service.GetFolder('\')
if ($env:OWNED_DISABLE -eq '1') { $folder.GetTask($env:OWNED_TASK).Enabled=$false; exit 0 }
try { $task=$folder.GetTask($env:OWNED_TASK) }
catch { if ($_.Exception.HResult -eq -2147024894) { @{state='MISSING';instances=@()} | ConvertTo-Json -Compress; exit 0 }; throw }
$instances=@($task.GetInstances(0) | ForEach-Object { @{instance_guid=$_.InstanceGuid;engine_pid=$_.EnginePID;state=$_.State} })
@{state=[int]$task.State;last_result=$task.LastTaskResult;last_run_time=$task.LastRunTime.ToUniversalTime().ToString('o');instances=$instances;
  action_arguments=$task.Definition.Actions.Item(1).Arguments;execution_time_limit=$task.Definition.Settings.ExecutionTimeLimit} | ConvertTo-Json -Depth 5 -Compress
'''
    result = subprocess.run([dispatch["manifest"]["powershell"], "-NoProfile", "-Command", script],
                            env={**os.environ, "OWNED_TASK": dispatch["reconciler_identity"] if disable else dispatch["task_identity"],
                                 "OWNED_DISABLE": "1" if disable else "0"},
                            capture_output=True, text=True, timeout=15, creationflags=subprocess.CREATE_NO_WINDOW)
    if result.returncode:
        raise RuntimeError(result.stderr.strip())
    snapshot = {} if disable else json.loads(result.stdout)
    if not disable and snapshot["state"] != "MISSING" and snapshot["action_arguments"] != dispatch["owner_arguments"]:
        raise RuntimeError("Scheduler task identity/action mismatch")
    return snapshot


def alive(identity):
    try:
        process = psutil.Process(identity["pid"])
        return process.create_time() == identity["created"] and process.is_running()
    except psutil.NoSuchProcess:
        return False


def live_processes(dispatch, owner):
    if dispatch.get("backend") == "linux-systemd-v1":
        from linux_collector import cgroup_processes
        return cgroup_processes(dispatch["control_group"])
    live = [owner] if owner and alive(owner) else []
    # The ownership job includes children born between journal samples and has no
    # breakaway flag. Query access failures defer; unrelated protected PIDs do not.
    helper = runpy.run_path(str(Path(__file__).with_name("finalizer-lifetime-repro.py")))
    count = helper["active_job_processes"](dispatch["job_name"])
    if count:
        live.append({"job_name": dispatch["job_name"], "active_processes": count})
    return live


def journal_tail(root):
    try:
        with (root / "observer.jsonl").open("rb") as handle:
            first = json.loads(handle.readline())
            handle.seek(0, 2)
            size = handle.tell()
            # ponytail: retain complete events in the last 64 KiB; raise this cap
            # only if forensic event size grows (never scan a full 24H journal).
            handle.seek(max(0, size - 65536))
            lines = handle.read().splitlines()
        for line in reversed(lines):
            try:
                return first, json.loads(line)
            except ValueError:
                continue
    except (FileNotFoundError, ValueError):
        pass
    return {}, {}


def native_terminal(dispatch):
    failure = Path(dispatch["run_root"]) / "terminal-failure.json"
    paths = [failure, Path(dispatch["expected_terminal_artifact"])]
    for path in paths:
        document = read(path)
        verdict = document.get("readiness_result", document.get("result"))
        if document.get("run_id") == dispatch["run_id"] and verdict in ("PASS", "FAIL", "PENDING_VALIDATION") and (path != failure or verdict == "FAIL"):
            return {"path": str(path), "sha256": hashlib.sha256(path.read_bytes()).hexdigest(), "verdict": verdict}
    return None


def reconcile(dispatch, *, query=scheduler, processes=live_processes, clock=time.time):
    state = Path(dispatch["state_root"])
    with locked(state) as acquired:
        if not acquired:
            return {"status": "OWNER_OR_RECONCILER_ACTIVE"}
        terminal = state / "external-terminal.json"
        if terminal.exists():
            return read(terminal)
        pending = state / "reconciliation.json"
        def defer(status, **fields):
            value = {"status": status, "last_observed_timestamp": utc(), **fields}
            atomic_save(pending, value)
            return value
        native = native_terminal(dispatch)
        if native:
            return defer("NATIVE_TERMINAL_PRESENT", native_terminal=native)
        try:
            snapshot = query(dispatch)
            owner = read(state / "owner.json")
            live = processes(dispatch, owner)
        except (OSError, RuntimeError, ValueError, psutil.Error, subprocess.SubprocessError) as error:
            return defer("OBSERVATION_UNAVAILABLE", error=str(error))
        if snapshot["state"] not in (1, 3, "MISSING") or snapshot.get("instances") or live:
            return defer("ACTIVE", task=snapshot, live_processes=live)
        previous = read(pending)
        since = previous.get("inactive_since") if previous.get("task") == snapshot else None
        now = clock()
        if since is None or now < since or now - since < GRACE_SECONDS:
            return defer("GRACE", task=snapshot, inactive_since=now if since is None or now < since else since)
        # Owner startups use the same lock. Recheck native publication after all
        # observations; no recognized publisher may remain live at this point.
        try:
            if query(dispatch) != snapshot or processes(dispatch, owner):
                return defer("STATE_CHANGED")
        except (OSError, RuntimeError, ValueError, psutil.Error, subprocess.SubprocessError) as error:
            return defer("OBSERVATION_UNAVAILABLE", error=str(error))
        native = native_terminal(dispatch)
        if native:
            return defer("NATIVE_TERMINAL_PRESENT", native_terminal=native)
        first, last = journal_tail(Path(dispatch["evidence_root"]))
        heartbeat = read(Path(dispatch["evidence_root"]) / "heartbeat.json") or last.get("last_heartbeat")
        driver = read(Path(dispatch["run_root"]) / "driver-pid.json")
        value = {"schema_version": "owned-lifetime-external-terminal-v1", "run_id": dispatch["run_id"],
                 "dispatch_id": dispatch["dispatch_id"], "task_identity": dispatch["task_identity"],
                 "owner_pid": owner.get("pid"), "owner_created": owner.get("created"),
                 "wrapper_pid": first.get("wrapper_pid"), "driver_pid": driver.get("pid") or (heartbeat or {}).get("driver_pid"),
                 "dispatch_timestamp": dispatch["dispatch_timestamp"], "last_observed_timestamp": utc(),
                 "task_scheduler_state": snapshot["state"], "task_last_result": snapshot.get("last_result"),
                 "task_scheduler_observation": snapshot, "inactive_since": since, "grace_seconds": GRACE_SECONDS,
                 "task_start_receipt": read(state / "task-start.json"), "job_name": dispatch["job_name"],
                 "recognized_live_processes": [],
                 "expected_terminal_artifact": dispatch["expected_terminal_artifact"],
                 "terminal_artifact_present": Path(dispatch["expected_terminal_artifact"]).exists(),
                 "valid_native_terminal_present": False, "last_journal_event": last, "last_heartbeat": heartbeat,
                 "classification": "OWNER_OR_TASK_TERMINATED", "final_verdict": "FAIL",
                 "evidence_source": "EXTERNAL_TASK_SCHEDULER_RECONCILIATION", "reconciler_pid": os.getpid(),
                 "published_timestamp": utc(), "scope": "process/run termination only; no market-data authority"}
        atomic_save(terminal, value)
        return value


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=("prepare", "record-start", "reconcile"))
    parser.add_argument("path", type=Path)
    parser.add_argument("--task-name")
    args = parser.parse_args()
    if args.operation == "prepare":
        manifest = read(args.path)
        plan = runpy.run_path(str(Path(__file__).with_name("owned-lifetime.py")))["plan"](manifest)
        for key in ("observer_python", "powershell", "node"):
            if not Path(manifest[key]).is_absolute() or not Path(manifest[key]).is_file():
                raise ValueError(f"explicit existing runtime required: {key}")
        manifest["reconciler_python"] = manifest.get("reconciler_python", manifest["observer_python"])
        if not Path(manifest["reconciler_python"]).is_absolute() or not Path(manifest["reconciler_python"]).is_file():
            raise ValueError("explicit existing reconciler runtime required")
        dispatch_path = Path(str(args.path.resolve()) + ".task.json")
        state = Path(plan["evidence_root"] + ".lifetime")
        state.mkdir()  # A dispatch and its evidence namespace are single-use.
        runner = Path(__file__).with_name("owned-lifetime.py")
        dispatch_id = str(uuid.uuid4())
        record = {**plan, "manifest": manifest, "manifest_path": str(args.path.resolve()),
                  "state_root": str(state), "dispatch_path": str(dispatch_path), "dispatch_id": dispatch_id,
                  "job_name": "Microstructure-Owned-" + dispatch_id,
                  "task_identity": args.task_name, "task_name": args.task_name,
                  "reconciler_identity": args.task_name + "-Reconcile", "dispatch_timestamp": utc(),
                  "owner_arguments": f'-B "{runner}" "{dispatch_path}"', "execution_time_limit": "PT0S"}
        if dispatch_path.exists():
            raise ValueError("manifest was already dispatched")
        atomic_save(dispatch_path, record)
        print(json.dumps(record))
    elif args.operation == "record-start":
        dispatch = read(args.path)
        atomic_save(Path(dispatch["state_root"]) / "task-start.json", json.load(sys.stdin))
    else:
        dispatch = read(args.path)
        result = reconcile(dispatch)
        print(json.dumps(result), flush=True)
        if result.get("final_verdict") == "FAIL" or result.get("status") == "NATIVE_TERMINAL_PRESENT":
            scheduler(dispatch, disable=True)
            return 0
        return 2  # Pending/unavailable is never a terminal success.
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

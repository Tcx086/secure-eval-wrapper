"""Bounded offline Windows finalizer experiment; never captures or edits source data.

The observer is outside its own test job, but may share an outer launcher job.
This experiment cannot prove survival of that outer launcher or explain a past exit.
Requires the already installed psutil in the observer interpreter. The --python
interpreter must have the repository's existing data dependencies installed.
"""
import argparse
import ctypes as C
from ctypes import wintypes as W
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import time

import psutil


def save(path, value):
    with path.open("w", encoding="utf-8") as handle:
        json.dump(value, handle, indent=2)
        handle.flush()
        os.fsync(handle.fileno())


def sha(path):
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def fixture(source, target):
    """Copy complete, still-active original landing markers; no invented authority."""
    source, target = source.resolve(), target.resolve()
    if target.is_relative_to(source) or source.is_relative_to(target):
        raise ValueError("source and experiment roots must be disjoint")
    target.mkdir()  # Never reuse an experiment's data or evidence.
    db = sqlite3.connect((source / "compaction/index/active-parts-v1.sqlite3").as_uri()
                         + "?mode=ro&immutable=1", uri=True)
    try:
        candidates = db.execute("SELECT DISTINCT introduced_by FROM parts WHERE descriptor IS NOT NULL "
                                "AND relative_path LIKE 'l2/schema_v1/venue=binance/symbol=BTCUSDT/%' "
                                "AND introduced_by LIKE 'commits/%' LIMIT 64").fetchall()
        files, markers = {}, []
        for (relative,) in candidates:
            marker = source / relative
            document = json.loads(marker.read_text())
            if not all(db.execute("SELECT 1 FROM parts WHERE relative_path=? AND descriptor IS NOT NULL",
                                  (item["relative_path"],)).fetchone() for item in document["files"]):
                continue
            proposed = {**files, **{item["relative_path"]: item for item in document["files"]}}
            if sum(item["byte_size"] for item in proposed.values()) > 16 * 1024 * 1024:
                continue
            files = proposed
            markers.append(relative)
            if len(markers) == 4:
                break
        if len(markers) != 4:
            raise ValueError("could not find four complete active landing groups within 16 MiB")
        hashes = {}
        for relative in [*files, *markers]:
            original = (source / relative).resolve()
            if not original.is_relative_to(source):
                raise ValueError("invalid source path")
            digest = sha(original)
            if relative in files and digest != files[relative]["sha256"]:
                raise ValueError("source hash mismatch")
            copy = target / "parquet" / relative
            copy.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(original, copy)  # Never hard-link mutable test files.
            if sha(copy) != digest:
                raise ValueError("copy hash mismatch")
            hashes[relative] = digest
        value = {"disposable": True, "root": str(target), "source": str(source),
                 "source_hashes": hashes, "markers": markers, "parts": len(files),
                 "rows": sum(item["row_count"] for item in files.values()),
                 "scope": "bounded original-data subset, not a full-dataset finalization proof"}
        save(target / "fixture.json", value)
        return value
    finally:
        db.close()


class BasicLimit(C.Structure):
    _fields_ = [("process_time", C.c_int64), ("job_time", C.c_int64), ("flags", W.DWORD),
                ("min_ws", C.c_size_t), ("max_ws", C.c_size_t), ("active", W.DWORD),
                ("affinity", C.c_size_t), ("priority", W.DWORD), ("scheduling", W.DWORD)]


class ExtendedLimit(C.Structure):
    _fields_ = [("basic", BasicLimit), ("io", C.c_uint64 * 6),
                ("process_memory", C.c_size_t), ("job_memory", C.c_size_t),
                ("peak_process_memory", C.c_size_t), ("peak_job_memory", C.c_size_t)]


def windows_api():
    api = C.WinDLL("kernel32", use_last_error=True)
    signatures = {
        "CreateJobObjectW": ([C.c_void_p, W.LPCWSTR], W.HANDLE),
        "OpenJobObjectW": ([W.DWORD, W.BOOL, W.LPCWSTR], W.HANDLE),
        "SetInformationJobObject": ([W.HANDLE, C.c_int, C.c_void_p, W.DWORD], W.BOOL),
        "QueryInformationJobObject": ([W.HANDLE, C.c_int, C.c_void_p, W.DWORD, C.c_void_p], W.BOOL),
        "AssignProcessToJobObject": ([W.HANDLE, W.HANDLE], W.BOOL),
        "OpenProcess": ([W.DWORD, W.BOOL, W.DWORD], W.HANDLE),
        "GetExitCodeProcess": ([W.HANDLE, C.POINTER(W.DWORD)], W.BOOL),
        "WaitForSingleObject": ([W.HANDLE, W.DWORD], W.DWORD),
        "CloseHandle": ([W.HANDLE], W.BOOL),
    }
    for name, (args, result) in signatures.items():
        getattr(api, name).argtypes, getattr(api, name).restype = args, result
    return api


def check(value):
    if not value:
        raise C.WinError(C.get_last_error())
    return value


def active_job_processes(name):
    """Query the named ownership job without relying on readable process environments."""
    api = windows_api()
    job = api.OpenJobObjectW(0x0004, False, name)  # JOB_OBJECT_QUERY
    if not job:
        if C.get_last_error() == 2:  # ERROR_FILE_NOT_FOUND: job no longer exists.
            return 0
        raise C.WinError(C.get_last_error())
    try:
        # JOBOBJECT_BASIC_ACCOUNTING_INFORMATION: four LARGE_INTEGERs, four DWORDs.
        accounting = C.create_string_buffer(48)
        check(api.QueryInformationJobObject(job, 1, accounting, C.sizeof(accounting), None))
        return W.DWORD.from_buffer(accounting, 40).value  # ActiveProcesses
    finally:
        api.CloseHandle(job)


def observe(args, root, fault, *, command=None, run_root=None, max_seconds=60):
    api = windows_api()
    limits = ExtendedLimit()
    known = bool(api.QueryInformationJobObject(None, 9, C.byref(limits), C.sizeof(limits), None))
    inherited = {"immediate_job_known": known, "flags": limits.basic.flags if known else None,
                 "kill_on_job_close": bool(limits.basic.flags & 0x2000) if known else None,
                 "outer_jobs": "UNKNOWN", "historical_exit_cause": "UNKNOWN"}
    job = check(api.CreateJobObjectW(None, os.environ.get("MICROSTRUCTURE_OWNED_JOB_NAME")))
    own_limits = ExtendedLimit()
    own_limits.basic.flags = 0x2000  # Only our disposable child's nested job.
    check(api.SetInformationJobObject(job, 9, C.byref(own_limits), C.sizeof(own_limits)))
    handles = {}
    start = time.monotonic()
    journal = (root / "observer.jsonl").open("x", encoding="utf-8")
    def event(value):
        journal.write(json.dumps({"epoch": time.time(), "elapsed_s": time.monotonic()-start, **value}) + "\n")
        journal.flush()
        os.fsync(journal.fileno())
    repo = Path(__file__).resolve().parents[2]
    command = command or [str(args.node), str(repo / "runtime/node_modules/tsx/dist/cli.mjs"),
               str(Path(__file__).with_name("finalizer-repro.ts")), str(root), str(args.python), fault]
    run_root = run_root or root
    save(root / "command.json", command)
    # Literal paths come from environment, never interpolated into PowerShell code.
    wrapper = root / "wrapper.ps1"
    wrapper.write_text("""$ErrorActionPreference = 'Stop'
$taskRoot = $env:FINALIZER_REPRO_ROOT
$taskArgs = @(Get-Content -LiteralPath (Join-Path $taskRoot 'command.json') -Raw | ConvertFrom-Json)
$taskUntil = [DateTime]::UtcNow.AddSeconds(15)
while (-not (Test-Path -LiteralPath (Join-Path $taskRoot 'go'))) {
  if ([DateTime]::UtcNow -gt $taskUntil) { throw 'observer did not release wrapper' }
  Start-Sleep -Milliseconds 50
}
$taskExit = 1
try { & $taskArgs[0] $taskArgs[1..($taskArgs.Count-1)]; $taskExit = $LASTEXITCODE }
finally { @{exit_code=$taskExit;pid=$PID;at=[DateTime]::UtcNow.ToString('o')} | ConvertTo-Json | Set-Content -LiteralPath (Join-Path $taskRoot 'wrapper-exit.json') }
exit $taskExit
""", encoding="utf-8")
    child = None
    injected = False
    timed_out = False
    last = None
    last_terminal = None
    reported_exits = set()
    with (root / "stdout.log").open("xb") as stdout, (root / "stderr.log").open("xb") as stderr:
        try:
            child = subprocess.Popen([str(args.powershell), "-NoProfile", "-File", str(wrapper)],
                                     env={**os.environ, "FINALIZER_REPRO_ROOT": str(root), "PYTHONDONTWRITEBYTECODE": "1"},
                                     stdout=stdout, stderr=stderr, creationflags=subprocess.CREATE_NO_WINDOW)
            assignment = check(api.OpenProcess(0x0100 | 0x0001, False, child.pid))
            try:
                check(api.AssignProcessToJobObject(job, assignment))
            finally:
                api.CloseHandle(assignment)
            event({"type": "START", "wrapper_pid": child.pid, "observer_pid": os.getpid(), "launcher_pid": os.getpid(), "launcher_parent_pid": os.getppid(),
                   "launcher_created": psutil.Process().create_time(),
                   "command": command, "wall_clock_limit_s": max_seconds, "driver_job_kill_on_close": True,
                   "create_new_process_group": False, "detached": False, "launcher": inherited})
            (root / "go").touch()
            while child.poll() is None:
                try:
                    processes = [psutil.Process(child.pid), *psutil.Process(child.pid).children(recursive=True)]
                except psutil.NoSuchProcess:
                    processes = []
                samples = []
                for process in processes:
                    try:
                        key = (process.pid, process.create_time())
                        if key not in handles:
                            handle = api.OpenProcess(0x1000 | 0x100000, False, process.pid)
                            if not handle:
                                event({"type": "PROCESS_HANDLE_UNAVAILABLE", "pid": process.pid,
                                       "created": key[1], "windows_error": C.get_last_error()})
                                continue
                            if not process.is_running():
                                api.CloseHandle(handle)
                                continue
                            handles[key] = handle
                            event({"type": "PROCESS_START", "pid": process.pid, "ppid": process.ppid(),
                                   "created": key[1], "command": process.cmdline()})
                        samples.append({"pid": process.pid, "created": key[1], "ppid": process.ppid(),
                                        "cpu_s": sum(process.cpu_times()[:2]), "rss": process.memory_info().rss,
                                        "io": process.io_counters()._asdict()})
                    except psutil.NoSuchProcess:
                        pass
                for key, handle in handles.items():
                    if key not in reported_exits and api.WaitForSingleObject(handle, 0) == 0:
                        status = W.DWORD()
                        check(api.GetExitCodeProcess(handle, C.byref(status)))
                        event({"type": "PROCESS_EXIT", "pid": key[0], "created": key[1], "windows_exit_status": status.value})
                        reported_exits.add(key)
                try:
                    last = json.loads((root / "heartbeat.json").read_text())
                except (FileNotFoundError, ValueError):
                    try:
                        status = json.loads((run_root / "l2/status.json").read_text())
                        driver = json.loads((run_root / "driver-pid.json").read_text())
                        last = {"driver_pid": driver["pid"], "child_pid": status.get("compaction_pid"),
                                "stage": status.get("maintenance_state"), "at": status.get("updated_at")}
                    except (FileNotFoundError, ValueError):
                        pass
                for name in ("combined-report.json", "v2-run-certificate.json", "terminal-failure.json", "driver-terminal.json"):
                    try:
                        document = json.loads((run_root / name).read_text())
                        last_terminal = {"path": str(run_root / name), "sha256": sha(run_root / name), "document": document}
                    except (FileNotFoundError, ValueError):
                        pass
                event({"type": "SAMPLE", "processes": samples, "last_heartbeat": last, "last_terminal_artifact": last_terminal})
                if (fault == "job-close" and last and last.get("child_pid")
                        and any(pid == last["child_pid"] for pid, _ in handles) and not injected):
                    event({"type": "INJECT_CLOSE_TEST_JOB", "classification": "LAUNCHER_LIFETIME_LIMIT"})
                    check(api.CloseHandle(job)); job = None; injected = True
                if max_seconds is not None and (time.monotonic() - start > max_seconds
                        or max(stdout.tell(), stderr.tell()) > 16 * 1024 * 1024):
                    event({"type": "OBSERVER_BUDGET_EXHAUSTED"})
                    timed_out = True
                    if job: check(api.CloseHandle(job)); job = None
                    break
                time.sleep(0.05 if max_seconds == 60 else 0.5)
            child.wait(timeout=10)
            exits = []
            for (pid, created), handle in handles.items():
                ended = api.WaitForSingleObject(handle, 5000) == 0
                code = W.DWORD()
                check(api.GetExitCodeProcess(handle, C.byref(code)))
                exits.append({"pid": pid, "created": created, "exited": ended,
                              "observed_exit_epoch": time.time() if ended else None,
                              "windows_exit_status": code.value if ended else None})
            try:
                native = json.loads((root / "driver-terminal.json").read_text())
            except (FileNotFoundError, ValueError):
                native = None
            for name in ("combined-report.json", "v2-run-certificate.json", "terminal-failure.json"):
                try:
                    document = json.loads((run_root / name).read_text())
                    last_terminal = {"path": str(run_root / name), "sha256": sha(run_root / name), "document": document}
                except (FileNotFoundError, ValueError):
                    pass
            try:
                wrapper_exit = json.loads((root / "wrapper-exit.json").read_text(encoding="utf-8-sig"))
            except (FileNotFoundError, ValueError):
                wrapper_exit = None
            document = last_terminal["document"] if last_terminal else {}
            if not isinstance(document, dict): document = {}
            native_result = document.get("readiness_result")
            expected_exit = {"PASS": 0, "FAIL": 1, "PENDING_VALIDATION": 2}.get(native_result) if isinstance(native_result, str) else None
            terminal_observed = (isinstance(document.get("run_id"), str) and bool(document["run_id"])
                                 and expected_exit is not None and wrapper_exit is not None
                                 and wrapper_exit["exit_code"] == child.returncode == expected_exit
                                 and not timed_out and not injected and all(item["exited"] for item in exits))
            complete = (child.returncode == 0 and not timed_out and not injected and native is not None
                        and native.get("result") == "PASS" and (root / "wrapper-exit.json").is_file()
                        and all(item["exited"] for item in exits))
            terminal = {"result": native_result if terminal_observed else "PASS" if complete else "FAIL",
                        "classification": "LAUNCHER_LIFETIME_LIMIT" if injected else "WRAPPER_TIMEOUT" if timed_out else "NONE" if complete else f"NATIVE_TERMINAL_{native_result}" if terminal_observed else "FINALIZER_CHILD_FAILURE" if native else "UNKNOWN",
                        "wrapper_exit_code": child.returncode, "exits": exits, "last_heartbeat": last,
                        "inherited_job": inherited, "injected": injected, "native_terminal": native,
                        "terminal_observed": terminal_observed, "last_terminal_artifact": last_terminal,
                        "independent_of_test_job": True, "independent_of_outer_launcher": False}
            event({"type": "TERMINAL", **terminal})
            save(root / "observer-terminal.json", terminal)
            return terminal
        except BaseException as error:
            failure = {"result": "FAIL", "classification": "INTERNAL_UNHANDLED_EXCEPTION",
                       "error": str(error), "last_heartbeat": last, "inherited_job": inherited}
            event({"type": "OBSERVER_FAILURE", **failure})
            save(root / "observer-terminal.json", failure)
            raise
        finally:
            if job: api.CloseHandle(job)
            if child and child.poll() is None: child.wait(timeout=10)
            for handle in handles.values(): api.CloseHandle(handle)
            journal.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("source", "output", "node", "python", "powershell"):
        parser.add_argument("--" + name, type=Path, required=True)
    args = parser.parse_args()
    args.output = args.output.resolve()
    if args.output.is_relative_to(args.source.resolve()) or args.source.resolve().is_relative_to(args.output):
        raise ValueError("experiment and source must be disjoint")
    args.output.mkdir()
    results = []
    logical_hashes = None
    for name in ("normal-1", "normal-2", "normal-3", "timeout", "nonzero", "corrupt", "job-close"):
        root = args.output / name
        copied = fixture(args.source, root)
        fault = "none" if name.startswith("normal") else name
        if fault == "corrupt":
            marker = root / "parquet" / copied["markers"][-1]
            obj = json.loads(marker.read_text())
            obj["files"][0]["sha256"] = "0" * 64
            save(marker, obj)
        outcome = observe(args, root, fault)
        preserved = all(sha(args.source / p) == digest for p, digest in copied["source_hashes"].items())
        expected = "PASS" if fault == "none" else "FAIL"
        row = {"case": name, "expected": expected, "observed": outcome["result"],
               "source_hashes_preserved": preserved, "parts": copied["parts"], "rows": copied["rows"],
               "classification": outcome["classification"]}
        results.append(row)
        save(args.output / "summary.json", {"cases": results, "historical_cause": "UNKNOWN", "blocker_b": "OPEN"})
        print(json.dumps(row), flush=True)
        assert preserved and outcome["result"] == expected, row
        assert all(item["exited"] for item in outcome["exits"]), outcome
        if fault == "none":
            native = json.loads((root / "driver-terminal.json").read_text())
            assert native["output"]["maintenance_quiescent"] and native["output"]["compactions"] > 0
            assert native["output"]["input_rows"] == native["output"]["output_rows"] == copied["rows"]
            logical_hashes = logical_hashes or native["output"]["logical_hashes"]
            assert native["output"]["logical_hashes"] == logical_hashes
        if fault in ("timeout", "nonzero", "corrupt"):
            native = outcome["native_terminal"]
            expected_error = {"timeout": "compactor timeout", "nonzero": "compactor exited (23)",
                              "corrupt": "committed L2 Parquet file failed verification"}[fault]
            assert native["result"] == "FAIL" and expected_error in native["error"], native
        if fault == "job-close":
            assert outcome["injected"] and not (root / "wrapper-exit.json").exists()
            assert not (root / "driver-terminal.json").exists()
            assert all(any(item["pid"] == pid for item in outcome["exits"])
                       for pid in (outcome["last_heartbeat"]["driver_pid"], outcome["last_heartbeat"]["child_pid"]))

    terminal_checks = []
    for name, native, code, expected in (
        ("terminal-pass", {"run_id": "exit-contract", "readiness_result": "PASS"}, 0, True),
        ("terminal-pass-exit-mismatch", {"run_id": "exit-contract", "readiness_result": "PASS"}, 1, False),
        ("terminal-fail", {"run_id": "exit-contract", "readiness_result": "FAIL"}, 1, True),
        ("terminal-pending", {"run_id": "exit-contract", "readiness_result": "PENDING_VALIDATION"}, 2, True),
        ("terminal-malformed", {}, 2, False),
        ("terminal-exit-mismatch", {"run_id": "exit-contract", "readiness_result": "FAIL"}, 0, False),
    ):
        root = args.output / name
        root.mkdir()
        command = [str(args.node), "-e",
                   "require('node:fs').writeFileSync(process.argv[1],process.argv[2]);process.exitCode=Number(process.argv[3]);setTimeout(()=>{},250)",
                   str(root / ("v2-run-certificate.json" if native.get("readiness_result") == "PASS" else "combined-report.json")), json.dumps(native), str(code)]
        outcome = observe(args, root, "none", command=command)
        assert outcome["terminal_observed"] is expected, outcome
        assert outcome["result"] == (native["readiness_result"] if expected else "FAIL"), outcome
        assert outcome["wrapper_exit_code"] == code and all(item["exited"] for item in outcome["exits"])
        terminal_checks.append({"case": name, "result": "PASS"})
    save(args.output / "terminal-contract.json", terminal_checks)
    print(json.dumps(terminal_checks), flush=True)


if __name__ == "__main__":
    main()

"""Linux deployment owner. Operational receipts only; native V2 retains data authority."""
import argparse
from contextlib import contextmanager, ExitStack
import grp
import hashlib
import json
import math
import os
from pathlib import Path
import pwd
import re
import shutil
import signal
import stat
import subprocess
import sys
import time
import uuid

import fcntl
import psutil

from owned_lifetime_state import alive, atomic_save, locked, native_terminal, read, utc
from v2_smoke_readiness import absolute, capacity_floor, directory_chain

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "backtest/discovery/data"))
import linux_storage
from collector_build import verify as verify_build

ROOT_KEYS = ("runtime_root", "factual_root", "staging_root", "dataset_root", "temporary_root")


def require(condition, message):
    if not condition:
        raise ValueError(message)


def output(command, **kwargs):
    return subprocess.check_output(command, text=True, timeout=30, **kwargs).strip()


def configuration(path):
    value = json.loads(path.read_text())
    keys = {"version", "operation", "run_id", "duration_ms", "shutdown_seconds", "expected_commit",
            "service_unit", "service_user", "service_group", "research_group", "hot_root", "archive_root",
            "node", "python", "hot_uuid", "hot_fstype", *ROOT_KEYS}
    require(isinstance(value, dict) and keys <= set(value) <= keys | {"producer_barrier_schema", "continuous_acquisition"} and value["version"] == 1, "invalid deployment configuration")
    require(value.get("producer_barrier_schema", "v2-producer-barrier-v1") in ("v2-producer-barrier-v1", "v2-producer-barrier-v2"), "invalid producer barrier schema")
    require(value["operation"] in ("capture", "recover"), "operation must be capture or explicit recover")
    require(re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}", value["run_id"]), "invalid run_id")
    require(type(value["duration_ms"]) is int and 0 < value["duration_ms"] <= 86_400_000, "duration must be 1ms..24H")
    require(type(value["shutdown_seconds"]) is int and 1 <= value["shutdown_seconds"] <= 120, "shutdown bound must be 1..120 seconds")
    require(re.fullmatch(r"[0-9a-f]{40}", value["expected_commit"]), "configure the exact deployed commit")
    require(re.fullmatch(r"[a-zA-Z0-9_.@-]+\.service", value["service_unit"]), "invalid systemd unit")
    for key in (*ROOT_KEYS, "hot_root", "node", "python"):
        absolute(value[key])
    if value["archive_root"] is not None:
        absolute(value["archive_root"])
    linux_storage.validate_config(value)
    require(type(value.get("continuous_acquisition",False)) is bool,"invalid continuous acquisition switch")
    require(not value.get("continuous_acquisition") or value.get("producer_barrier_schema")=="v2-producer-barrier-v2","continuous acquisition requires hourly V2")
    return value


def environment(config):
    result = {**os.environ, "MICROSTRUCTURE_ROLE": "COLLECTOR", "MICROSTRUCTURE_MANAGED_LINUX": "1",
            "MICROSTRUCTURE_NODE": config["node"], "MICROSTRUCTURE_PYTHON": config["python"],
            "MICROSTRUCTURE_RECONCILER_PYTHON": config["python"], "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONNOUSERSITE": "1", "TMPDIR": config["temporary_root"]}
    if config.get('continuous_acquisition'):
        campaign=Path('/etc/microstructure/campaign.json')
        info=systemd_properties('microstructure-campaign.service')
        result.update(MICROSTRUCTURE_CONTINUOUS='1',MICROSTRUCTURE_CAMPAIGN_SHA=hashlib.sha256(campaign.read_bytes()).hexdigest(),
                      MICROSTRUCTURE_CAMPAIGN_INVOCATION=info['InvocationID'],
                      MICROSTRUCTURE_FINALIZATION_SECONDS=str(read(campaign)['profile']['finalization_seconds']))
    else:
        for key in ('MICROSTRUCTURE_CONTINUOUS','MICROSTRUCTURE_CAMPAIGN_SHA','MICROSTRUCTURE_CAMPAIGN_INVOCATION','MICROSTRUCTURE_FINALIZATION_SECONDS'):
            result.pop(key,None)
    return result



def command(config, operation):
    args = [config["node"], str(REPO / "runtime/dist/src/cli.js"), "microstructure-v2-" + operation,
            "--root", str(Path(config["factual_root"]) / config["run_id"])]
    if operation != "recover":
        args += ["--run-id", config["run_id"]]
    if operation == "capture":
        args += ["--duration-ms", str(config["duration_ms"])]
        if "producer_barrier_schema" in config:
            args += ["--producer-barrier-schema", config["producer_barrier_schema"]]
    return args


def control_group(pid):
    groups = Path(f"/proc/{pid}/cgroup").read_text().splitlines()
    unified = [line[3:] for line in groups if line.startswith("0::")]
    require(len(unified) == 1 and unified[0] != "/" and ".." not in Path(unified[0]).parts,
            "managed Collector requires a dedicated cgroup v2 service")
    return unified[0]


def cgroup_processes(group):
    require(group.startswith("/") and group != "/" and ".." not in Path(group).parts, "invalid cgroup")
    root = Path("/sys/fs/cgroup") / group.lstrip("/")
    processes = []
    if not root.exists():
        return processes
    for listing in [root / "cgroup.procs", *root.glob("**/cgroup.procs")]:
        for pid in listing.read_text().split():
            try:
                proc = psutil.Process(int(pid))
                if proc.status() != psutil.STATUS_ZOMBIE:
                    processes.append({"pid": proc.pid, "created": proc.create_time()})
            except psutil.NoSuchProcess:
                pass
    return list({item["pid"]: item for item in processes}.values())


def systemd_properties(unit):
    result = output(["systemctl", "show", unit, "--property=MainPID,InvocationID,ControlGroup,ActiveState,SubState,KillMode"])
    return dict(line.split("=", 1) for line in result.splitlines() if "=" in line)


def service_snapshot(dispatch):
    owner = read(Path(dispatch["state_root"]) / "owner.json")
    info = systemd_properties(dispatch["task_identity"])
    require(owner and alive(owner) and owner["boot_id"] == Path("/proc/sys/kernel/random/boot_id").read_text().strip(), "owner identity lost")
    require(info.get("MainPID") == str(owner["pid"]) and info.get("InvocationID") == dispatch["invocation_id"], "systemd invocation/owner mismatch")
    require(info.get("ControlGroup") == dispatch["control_group"] == control_group(owner["pid"]) == control_group(os.getpid()), "owner/validator cgroup mismatch")
    require(info.get("ActiveState") in ("active", "activating", "deactivating") and info.get("KillMode") == "mixed", "systemd ownership configuration mismatch")
    return {"state": 4, "instances": [info], "backend": "linux-systemd-v1"}


def clock_status(text):
    fields = dict(line.split(":", 1) for line in text.splitlines() if ":" in line)
    fields = {key.strip(): value.strip() for key, value in fields.items()}
    offset = float(fields["System time"].split()[0])
    require(fields.get("Leap status") == "Normal" and 1 <= int(fields["Stratum"]) <= 15 and math.isfinite(offset), "chrony is not synchronized")
    require(not fields["Reference ID"].startswith("7F7F0101"), "chrony local mode is not external synchronization")
    return {"sync_state": fields["Leap status"], "offset_seconds": offset,
            "offset_description": fields["System time"], "stratum": int(fields["Stratum"]), "source": fields["Reference ID"]}


@contextmanager
def probe_lock(path):
    # Read-only preflight never creates a lock, directory, run or exchange socket.
    if not path.exists():
        yield
        return
    require(not path.is_symlink(), f"linked lock: {path}")
    with path.open("rb") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise ValueError(f"active writer lock: {path}") from error
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def prior_dispatch(config):
    active = Path(config["runtime_root"]) / "active.json"
    if not active.exists():
        return None
    pointer = read(active)
    require(set(pointer) == {"attempt"} and re.fullmatch(r"[0-9a-f]{32}", pointer["attempt"]), "invalid active owner evidence")
    dispatch = read(active.parent / pointer["attempt"] / "dispatch.json")
    require(dispatch and Path(dispatch["state_root"]) == active.parent / pointer["attempt"], "missing/mismatched dispatch evidence")
    return dispatch


def prior_check(config):
    prior = prior_dispatch(config)
    if prior:
        state = Path(prior["state_root"])
        identity = read(state / "owner.json")
        require(not identity or not alive(identity), "conflicting live Collector owner")
        with probe_lock(state / "owner.lock"):
            pass
        if not (state / "lifecycle.json").is_file():
            require(config["operation"] == "recover" and prior["run_root"] == str(Path(config["factual_root"]) / config["run_id"]),
                    "unfinished prior owner: explicit recovery of that run required")
        # A dead owner does not prove its workers are dead. Ignore only this
        # preflight process; the service cgroup must otherwise be empty.
        require(not [p for p in cgroup_processes(prior["control_group"]) if p["pid"] != os.getpid()], "prior cgroup still has workers")
    return prior


def maintenance_admission(config, active=False):
    helper = Path('/usr/local/libexec/acquisition-maintenance-policy')
    source = REPO / 'deploy/linux/maintenance/acquisition-maintenance-policy'
    info = helper.lstat()
    require(stat.S_ISREG(info.st_mode) and info.st_uid == 0 and not info.st_mode & 0o022
            and hashlib.sha256(helper.read_bytes()).digest() == hashlib.sha256(source.read_bytes()).digest(),
            'maintenance helper missing, untrusted or differs from pinned release; synchronize deployment')
    module = helper.with_name('continuous_lease.py')
    module_source = source.with_name('continuous_lease.py')
    if module_source.exists():
        info = module.lstat()
        require(stat.S_ISREG(info.st_mode) and info.st_uid == 0 and not info.st_mode & 0o022
                and hashlib.sha256(module.read_bytes()).digest() == hashlib.sha256(module_source.read_bytes()).digest(),
                'continuous maintenance module differs from pinned release')
    args = ['/usr/bin/python3', '-I', str(helper), 'preflight', '--unit', config['service_unit'],
            '--seconds', str((config['duration_ms'] + 999) // 1000 + config['shutdown_seconds'])]
    if active:
        args.append('--require-active')
    result = subprocess.run(args, text=True, capture_output=True, timeout=90)
    require(result.returncode == 0, 'host maintenance admission failed: ' + result.stderr.strip())
    report = json.loads(result.stdout)
    require(report.get('result') == 'PASS' and report.get('unit') == config['service_unit'],
            'invalid host maintenance admission response')
    return report


def preflight(config, *, active=False):
    require(sys.platform == "linux", "production Collector requires Linux")
    require(os.environ.get("MICROSTRUCTURE_ROLE") == "COLLECTOR", "explicit MICROSTRUCTURE_ROLE=COLLECTOR required")
    user, group, readers = pwd.getpwnam(config["service_user"]), grp.getgrnam(config["service_group"]), grp.getgrnam(config["research_group"])
    require(os.geteuid() == user.pw_uid != 0 and os.getegid() == group.gr_gid and group.gr_gid != readers.gr_gid, "run preflight as the dedicated non-root Collector account")
    roots = {key: directory_chain(absolute(config[key])) for key in ROOT_KEYS}
    hot = directory_chain(absolute(config["hot_root"]))
    require(hot.is_mount(), "required hot storage mount is absent")
    for key, root in roots.items():
        require(root.is_dir() and os.access(root, os.R_OK | os.W_OK | os.X_OK), f"missing/unwritable {key}")
        info = root.stat()
        expected_mode = 0o750 if key == "dataset_root" else 0o700
        require(info.st_uid == user.pw_uid and info.st_gid == (readers.gr_gid if key == "dataset_root" else group.gr_gid)
                and stat.S_IMODE(info.st_mode) == expected_mode, f"wrong ownership/mode: {key}")
        if key in ("factual_root", "staging_root", "dataset_root"):
            require(root != hot and root.is_relative_to(hot), f"{key} must be under hot mount")
        require(not root.is_relative_to(REPO) and not REPO.is_relative_to(root), "repository and writable roots must be separate")
    require(all(not a.is_relative_to(b) and not b.is_relative_to(a) for i, a in enumerate(roots.values()) for b in list(roots.values())[i+1:]), "roots overlap")
    require(roots["staging_root"].stat().st_dev == roots["dataset_root"].stat().st_dev, "staging/publication must share filesystem")
    storage = linux_storage.health(config)
    # Mode masks also prohibit writable named-user ACLs on the publication root.
    require(not os.access(REPO, os.W_OK), "Collector must not own a writable code checkout")
    for parent in roots["dataset_root"].parents:
        require(parent.stat().st_mode & 0o001 or parent.stat().st_gid == readers.gr_gid and parent.stat().st_mode & 0o010,
                f"Research group cannot traverse publication parent: {parent}")
    git = ["git", "-c", f"safe.directory={REPO}", "-C", str(REPO)]
    require(output([*git, "rev-parse", "HEAD"]) == config["expected_commit"] and not output([*git, "status", "--porcelain"]), "deployed source must match a clean exact commit")
    require(Path(sys.executable).absolute() == Path(config["python"]).absolute() and sys.version_info >= (3, 11), "run with configured Python environment >=3.11")
    require(Path(config["node"]).is_file() and os.access(config["node"], os.X_OK), "configured Node unavailable")
    version = output([config["node"], "--version"])
    require(version == "v" + read(REPO / "runtime/package.json")["engines"]["node"], "Node version differs from repository pin")
    env = environment(config)
    output([config["python"], "-B", "-c", "import duckdb,numpy,pandas,pyarrow,pytz,yaml,psutil"], env=env)
    output([config["python"], "-B", "-m", "pip", "check"], env=env)
    build_receipt = verify_build(REPO, config["expected_commit"])
    output([config["node"], "--input-type=module", "-e", "await import('ws'); await import('zod');"],
           cwd=REPO / "workstation", env=env)
    sys.path.insert(0, str(REPO))
    from backtest.discovery.data.v2_manifest import load_manifest
    from backtest.discovery.data.node_role import NodeRoots
    manifest = load_manifest()
    NodeRoots(role="COLLECTOR", datasets=roots["dataset_root"], factual=roots["factual_root"], staging=roots["staging_root"])
    minimum = capacity_floor()
    disks = {key: shutil.disk_usage(root).free for key, root in roots.items()}
    require(all(free >= minimum for free in disks.values()), f"free disk below existing safety floor: {minimum}")
    clock = clock_status(output(["chronyc", "-n", "tracking"]))
    with probe_lock(roots["runtime_root"] / "owner.lock"):
        prior_check(config)
    with probe_lock(roots["factual_root"] / "owner.lock"):
        pass
    # Existing publication lock location; no recursive scans of factual data.
    with probe_lock(roots["staging_root"] / "compaction" / "publisher.lock"):
        pass
    run = roots["factual_root"] / config["run_id"]
    directory_chain(run)
    for directory in (run / "compaction", run / "l2-data" / config["run_id"] / "parquet" / "compaction"):
        for lock in directory.glob("*.lock"):
            with probe_lock(lock):
                pass
    if config["operation"] == "capture":
        require(not run.exists(), "capture requires a fresh run_id/root; use explicit recovery")
    else:
        require(read(run / "v2-run-contract.json").get("commit_sha") == config["expected_commit"], "recovery requires original run and commit")
    paths = json.loads(output(command(config, "path-preflight"), cwd=REPO, env=env))
    require(paths.get("result") == "PASS", "native V2 path/config admission failed")
    # Check remaining protection after slower build/storage/path observations.
    maintenance = maintenance_admission(config, active) if config['operation'] == 'capture' else None
    return {"result": "PASS", "commit": config["expected_commit"], "build": build_receipt, "node": version, "clock": clock,
            "maintenance": maintenance, "minimum_free_bytes": minimum, "free_bytes": disks, "storage": storage, "source_products": len(manifest["products"]),
            "archive_required": False, "archive_present": bool(config["archive_root"] and Path(config["archive_root"]).is_dir()), "paths": paths}


def failure(dispatch, reason):
    state = Path(dispatch["state_root"])
    value = {"schema_version": "owned-lifetime-external-terminal-v1", "run_id": dispatch["run_id"],
             "dispatch_id": dispatch["dispatch_id"], "final_verdict": "FAIL", "classification": reason,
             "published_timestamp": utc(), "scope": "process/run termination only; no market-data authority"}
    if not (state / "external-terminal.json").exists():
        atomic_save(state / "external-terminal.json", value)
    return value


def canary_environment(config):
    name = os.environ.get("MICROSTRUCTURE_CANARY_WINDOW")
    if name is None:
        require("MICROSTRUCTURE_CANARY_DEADLINE_MS" not in os.environ, "Canary deadline requires trusted handoff")
        return {}
    path = Path(name)
    info = path.lstat()
    require(stat.S_ISREG(info.st_mode) and info.st_uid == 0 and not info.st_mode & 0o022, "untrusted Canary window")
    value = json.loads(path.read_text())
    require(isinstance(value, dict) and {'run_id', 'target', 'duration_ms', 'boot_id', 'deadline_ms', 'deadline_monotonic'} <= value.keys(),
            'incomplete Canary window')
    require(value["run_id"] == config["run_id"] and value["target"] == config["service_unit"] and config["operation"] == "capture"
            and value["duration_ms"] == config["duration_ms"]
            and value["boot_id"] == Path("/proc/sys/kernel/random/boot_id").read_text().strip(), "Canary window identity mismatch")
    require(type(value["deadline_ms"]) is int and isinstance(value["deadline_monotonic"], (float, int))
            and math.isfinite(value["deadline_monotonic"]), "invalid Canary deadline")
    remaining = value["deadline_monotonic"] - time.monotonic()
    require(0 < remaining <= config["duration_ms"] / 1000, "expired Canary window")
    require(abs(value["deadline_ms"] - time.time() * 1000 - remaining * 1000) < 250, "Canary window clock mismatch")
    return {"MICROSTRUCTURE_CANARY_DEADLINE_MS": str(value["deadline_ms"]),
            "MICROSTRUCTURE_CANARY_DEADLINE_MONOTONIC": str(value["deadline_monotonic"])}


def supervise(args, *, env, cwd, state, grace, storage_command=None, storage_identity=None):
    """Driver stays in the service cgroup; its own group gives bounded local cleanup."""
    interrupted = None
    deadline = None
    child = None
    probe = None
    storage_failure = None
    next_check = time.monotonic()
    probe_started = None
    planned = False

    def stop(signum, _frame):
        nonlocal interrupted, deadline
        if interrupted is None:
            interrupted = signum
            deadline = min(deadline, time.monotonic() + grace) if deadline is not None else time.monotonic() + grace
            if child is not None and child.poll() is None:
                child.send_signal(signal.SIGTERM)

    def planned_stop(_signum, _frame):
        nonlocal deadline, planned
        # An early or unconfigured notification is an ordinary failure, never a PASS.
        if time.time() * 1000 < int(env["MICROSTRUCTURE_CANARY_DEADLINE_MS"]):
            stop(signal.SIGTERM, None)
            return
        planned = True
        cutoff = float(env.get("MICROSTRUCTURE_CANARY_DEADLINE_MONOTONIC", time.monotonic()))
        deadline = min(deadline, cutoff + grace) if deadline is not None else cutoff + grace
        if child is not None and child.poll() is None:
            child.send_signal(signal.SIGUSR2)

    previous = {s: signal.signal(s, stop) for s in (signal.SIGTERM, signal.SIGINT)}
    if "MICROSTRUCTURE_CANARY_DEADLINE_MS" in env:
        previous[signal.SIGUSR2] = signal.signal(signal.SIGUSR2, planned_stop)
    forced = False
    try:
        child = subprocess.Popen(args, env=env, cwd=cwd, start_new_session=True)
        atomic_save(state / "driver.json", {"pid": child.pid, "created": psutil.Process(child.pid).create_time()})
        if interrupted is not None:
            child.send_signal(signal.SIGTERM)
        elif planned:
            child.send_signal(signal.SIGUSR2)
        while True:
            code = child.poll()
            # A completed driver cannot discard a probe started during its lifetime.
            if code is not None and (probe is None or interrupted is not None):
                break
            now = time.monotonic()
            if storage_command and interrupted is None:
                if code is None and probe is None and now >= next_check:
                    probe = subprocess.Popen(storage_command, env=env, cwd=cwd, stdout=subprocess.PIPE,
                                             stderr=subprocess.DEVNULL, text=True)
                    probe_started = now
                if probe is not None:
                    if probe.poll() is not None:
                        try:
                            observation = json.loads(probe.stdout.read(16384))
                            if probe.returncode or observation.get("result") != "PASS":
                                storage_failure = observation.get("reason", "STORAGE_CHECK_FAILED")
                            elif any(observation.get(key) != storage_identity.get(key) for key in ("mount_id", "device", "uuid", "fstype")):
                                storage_failure = "STORAGE_IDENTITY_CHANGED"
                            else:
                                atomic_save(state / "storage-health.json", {**observation, "at": utc()})
                        except (ValueError, AttributeError):
                            storage_failure = "STORAGE_CHECK_FAILED"
                        probe.stdout.close()
                        probe = None
                        next_check = now + linux_storage.CHECK_SECONDS
                    elif now - probe_started >= linux_storage.CHECK_SECONDS:
                        storage_failure = "STORAGE_CHECK_TIMEOUT"
                    if storage_failure:
                        # Stop first; a failure writing evidence must not delay termination.
                        stop(signal.SIGTERM, None)
                        atomic_save(state / "storage-health.json", {"result": "FAIL", "reason": storage_failure, "at": utc()})
            if deadline is not None and time.monotonic() >= deadline:
                forced = True
                os.killpg(child.pid, signal.SIGKILL)
                break
            time.sleep(0.05)
        code = child.wait()
        try:
            os.killpg(child.pid, 0)
            leaked = True
        except ProcessLookupError:
            leaked = False
        return {"exit_code": 128 + interrupted if interrupted else (code if code >= 0 else 128 - code),
                "driver_exit_code": code, "signal": interrupted, "forced": forced, "remaining_group": leaked,
                "storage_failure": storage_failure}
    finally:
        if probe is not None:
            probe.kill()
            try:
                probe.wait(timeout=1)
            except subprocess.TimeoutExpired:
                pass  # Uninterruptible device I/O remains owned by the systemd cgroup.
            probe.stdout.close()
        # Also clean grandchildren left by a failed driver. systemd owns any
        # process that deliberately changed group; cgroup cleanup is final.
        if child is not None:
            try:
                os.killpg(child.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            child.wait()
        for signum, handler in previous.items():
            signal.signal(signum, handler)


def finalize(config):
    """ExecStopPost: systemd already cleaned the group, including an owner SIGKILL."""
    runtime = Path(config["runtime_root"])
    with locked(runtime) as acquired:
        require(acquired, "owner is still active")
        dispatch = prior_dispatch(config)
        if not dispatch:
            return
        state = Path(dispatch["state_root"])
        require(not [p for p in cgroup_processes(dispatch["control_group"]) if p["pid"] != os.getpid()], "cgroup cleanup not complete")
        with locked(state) as acquired:
            require(acquired, "prior lifetime lock active")
            if not (state / "lifecycle.json").exists():
                atomic_save(state / "lifecycle.json", failure(dispatch, "OWNER_OR_SERVICE_TERMINATED"))


def run(config):
    admission = preflight(config, active=True)
    runtime = Path(config["runtime_root"])
    with ExitStack() as locks:
        for root in (runtime, Path(config["factual_root"])):
            require(locks.enter_context(locked(root)), "Collector already running")
        prior = prior_check(config)
        info = systemd_properties(config["service_unit"])
        group = control_group(os.getpid())
        require(info.get("MainPID") == str(os.getpid()) and info.get("ControlGroup") == group
                and info.get("InvocationID") == os.environ.get("INVOCATION_ID") and info.get("KillMode") == "mixed", "run requires foreground systemd ownership")
        if config["operation"] == "recover" and prior and not (Path(prior["state_root"]) / "lifecycle.json").exists():
            atomic_save(Path(prior["state_root"]) / "lifecycle.json", failure(prior, "EXPLICIT_RECOVERY_AFTER_OWNER_LOSS"))
        attempt = uuid.uuid4().hex
        state = runtime / attempt
        state.mkdir(mode=0o700)
        atomic_save(state / "preflight.json", admission)
        print(json.dumps({"event": "COLLECTOR_ADMITTED", "attempt": attempt, **admission}), flush=True)
        run_root = Path(config["factual_root"]) / config["run_id"]
        dispatch = {"backend": "linux-systemd-v1", "dispatch_id": attempt, "run_id": config["run_id"],
                    "state_root": str(state), "run_root": str(run_root), "task_identity": config["service_unit"],
                    "expected_terminal_artifact": str(run_root / "v2-run-certificate.json"),
                    "invocation_id": info["InvocationID"], "control_group": group, "dispatch_timestamp": utc(), "operation": config["operation"], "deployment": config}
        atomic_save(state / "dispatch.json", dispatch)
        atomic_save(runtime / "active.json", {"attempt": attempt})
        with locked(state) as acquired:
            require(acquired, "attempt lock conflict")
            atomic_save(state / "owner.json", {"pid": os.getpid(), "created": psutil.Process().create_time(), "at": utc(),
                                               "boot_id": Path("/proc/sys/kernel/random/boot_id").read_text().strip()})
            try:
                receipt = supervise(command(config, config["operation"]), env={**environment(config), **canary_environment(config), "MICROSTRUCTURE_OWNER_DISPATCH": str(state / "dispatch.json")},
                                    cwd=REPO, state=state, grace=config["shutdown_seconds"],
                                    storage_command=[config["python"], "-B", str(REPO / "backtest/discovery/data/linux_storage.py"), "--probe"],
                                    storage_identity=admission["storage"])
                # Failed storage must not block shutdown on another read from the hot disk.
                session_path=run_root/'continuous-session-terminal.json'
                session=read(session_path) if config.get('continuous_acquisition') and session_path.exists() else None
                native = native_terminal(dispatch) if not receipt["storage_failure"] and not config.get('continuous_acquisition') else None
                success = receipt["exit_code"] == 0 and not receipt["storage_failure"] and not receipt["remaining_group"] and (config["operation"] == "recover" or native and native["verdict"] == "PASS" or session and session.get("result")=="STOPPED_WITH_EVIDENCE" and session.get("pending_spool")==0 and session.get("maintenance_quiescent") is True)
                if not success:
                    failure(dispatch, receipt["storage_failure"] or "INTERRUPTED_OR_CHILD_FAILED_OR_NATIVE_TERMINAL_MISSING")
                atomic_save(state / "lifecycle.json", {**receipt, "operation": config["operation"], "native_terminal": native,
                            "session_terminal":session, "status": ("DERIVED_RECOVERY_COMPLETE" if config["operation"] == "recover" else "COMPLETED") if success else "FAIL", "at": utc()})
                return 0 if success else receipt["exit_code"] or 1
            except BaseException:
                failure(dispatch, "OWNER_EXCEPTION")
                raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=("preflight", "run", "finalize"))
    parser.add_argument("--config", type=Path, required=True)
    args = parser.parse_args()
    require(args.config.is_file() and not args.config.is_symlink() and args.config.stat().st_uid == 0
            and not args.config.stat().st_mode & 0o022, "deployment config must be an administrator-owned, non-writable regular file")
    directory_chain(args.config.absolute().parent)
    require(not os.access(args.config.parent, os.W_OK), "Collector must not be able to replace its deployment configuration")
    config = configuration(args.config)
    os.environ["COLLECTOR_CONFIG"] = str(args.config.absolute())
    if args.operation == "preflight":
        print(json.dumps(preflight(config)), flush=True)
        return 0
    if args.operation == "finalize":
        finalize(config)
        return 0
    return run(config)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (ValueError, OSError, KeyError, subprocess.SubprocessError, psutil.Error) as error:
        print(json.dumps({"result": "FAIL", "error": str(error)}), file=sys.stderr, flush=True)
        raise SystemExit(1)

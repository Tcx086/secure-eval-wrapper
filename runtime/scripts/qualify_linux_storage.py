"""Opt-in, privileged, disposable ext4/systemd qualification. Never production storage.

The fixture replaces exchange acquisition and full deployment preflight only.
Storage health/probes, run/supervise/finalize, locks, receipts and systemd are real.
No native acceptance or certificate is synthesized. Evidence is never deleted.
"""
import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import shlex
import signal
import stat
import subprocess
import sys
import time
import traceback
import uuid

HERE = Path(__file__).resolve()
REPO = HERE.parents[2]
PREFIX = "microstructure-qualification-"
CASES = ("valid", "wrong-uuid", "missing", "readonly", "race", "mount-loss")
IMAGE_BYTES = 56 * 1024**3
MAX_ALLOCATED = 128 * 1024**2
HOST_RESERVE = 70 * 1024**3
EXECUTION_SECONDS = 600
DIAGNOSTIC_BYTES = 8192
DIAGNOSTIC_SECONDS = 5
_budget_check = None
_evidence_base = None
_diagnostic_args = ()


def require(ok, message):
    if not ok:
        raise RuntimeError(message)


def command(*args, check=True):
    if _budget_check:
        _budget_check()
    args = [str(a) for a in args]
    try:
        result = subprocess.run(args, check=check, text=True,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=40)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError) as error:
        command_failure(args, error)
        raise
    if result.returncode:
        command_failure(args, result)
    return result


@contextmanager
def diagnostic_scope(base):
    global _evidence_base, _diagnostic_args
    previous = _evidence_base, _diagnostic_args
    _evidence_base, _diagnostic_args = base, ()
    try:
        yield
    finally:
        _evidence_base, _diagnostic_args = previous


def diagnostic_text(value, args=()):
    """Redact before truncation, including secrets echoed without their argument names."""
    args = tuple(args) + _diagnostic_args
    sensitive = r"password|passwd|passphrase|secret|token|credential|authorization|api[_-]?key|access[_-]?key|private[_-]?key|identityfile|identity-file|cookie"
    secrets = {value for key, value in os.environ.items() if re.search(sensitive, key, re.I) and value}
    for index, arg in enumerate(args):
        if arg.startswith("Environment="):
            try:
                assignments = shlex.split(arg.partition("=")[2])
            except ValueError:
                assignments = [arg.partition("=")[2]]
            for assignment in assignments:
                key, _, secret = assignment.partition("=")
                if secret.strip("'\"") and key not in ("COLLECTOR_CONFIG", "MICROSTRUCTURE_ROLE", "PYTHONDONTWRITEBYTECODE"):
                    secrets.add(secret.strip("'\""))
        elif re.search(sensitive, arg.partition("=")[0], re.I) or arg == "-i":
            secret = arg.partition("=")[2] if "=" in arg else (args[index + 1] if index + 1 < len(args) else "")
            if secret:
                secrets.add(secret)
    text = value.decode("utf-8", errors="replace") if isinstance(value, bytes) else str(value or "")
    for secret in sorted(secrets, key=len, reverse=True):
        for spelling in (secret, repr(secret)[1:-1], json.dumps(secret)[1:-1]):
            text = text.replace(spelling, "[REDACTED]")
    text = re.sub(r"-----BEGIN [^-]*PRIVATE KEY-----.*?(?:-----END [^-]*PRIVATE KEY-----|$)",
                  "[REDACTED PRIVATE KEY]", text, flags=re.S)
    text = re.sub(r"Environment=.*", "Environment=[REDACTED]", text)
    text = re.sub(r"(?im)((?:Authorization|Cookie|Set-Cookie):)[^\n]*", r"\1 [REDACTED]", text)
    text = re.sub(r"(?i)\b(Bearer|Basic)\s+[^\s'\"]+", r"\1 [REDACTED]", text)
    text = re.sub(rf'''(?i)(\b[\w.-]*(?:{sensitive})[\w.-]*["']?\s*[:=]\s*)(?:"[^"]*"|'[^']*'|[^\s,;]+)''',
                  r"\1[REDACTED]", text)
    text = re.sub(r"(://)[^/\s:@]+:[^/\s@]+@", r"\1[REDACTED]@", text)
    text = re.sub(r"(?<![^\s'\"])[^\s'\"]*[/\\]\.ssh[/\\][^\s'\"]+", "[REDACTED KEY PATH]", text)
    encoded = text.encode("utf-8", errors="replace")
    truncated = len(encoded) > DIAGNOSTIC_BYTES
    marker = "\n[TRUNCATED]" if truncated else ""
    return dict(text=encoded[:DIAGNOSTIC_BYTES - len(marker)].decode("utf-8", errors="ignore") + marker,
                truncated=truncated, limit_bytes=DIAGNOSTIC_BYTES)


def failure_classification(snapshot, output):
    # Only explicit diagnostic messages/state establish a category; exit 1 alone cannot.
    patterns = (
        ("UNIT PROPERTY REJECTION", r"(?i)(unknown (?:assignment|property)|failed to set (?:unit )?propert|cannot set property|invalid property assignment)[^\n]*"),
        ("SANDBOX FAILURE", r"(?i)(failed at step (?:NAMESPACE|SECCOMP|CAPABILITIES|NO_NEW_PRIVILEGES|CHROOT)|status=\d+/(?:NAMESPACE|SECCOMP|CAPABILITIES|NO_NEW_PRIVILEGES|CHROOT))[^\n]*"),
        ("MOUNT DEPENDENCY FAILURE", r"(?im)^[^\n]*(?:dependency[^\n]*\.mount[^\n]*fail|\.mount[^\n]*dependency[^\n]*fail)[^\n]*"),
        ("EXECUTION FAILURE", r"(?i)(failed at step EXEC|status=\d+/EXEC)[^\n]*"),
    )
    for category, pattern in patterns:
        match = re.search(pattern, output)
        if match:
            return dict(category=category, evidence=match.group(0))
    if snapshot.get("unit_presence") == "present" and snapshot.get("properties", {}).get("ActiveState") == "failed":
        return dict(category="UNIT STARTUP FAILURE", evidence="ActiveState=failed")
    return dict(category="UNKNOWN FAILURE", evidence="No specific startup cause established")


def systemd_failure_snapshot(unit, args):
    deadline = time.monotonic() + DIAGNOSTIC_SECONDS
    snapshot = {}
    queries = (
        ("show", ("systemctl", "show", unit, "-p", "Id,LoadState,ActiveState,SubState,Result,MainPID,"
                  "ExecMainCode,ExecMainStatus,StatusErrno,StatusText,Transient,User,Group,Restart,"
                  "ControlGroup,InvocationID,Requires,BindsTo,After,AssertResult,ConditionResult")),
        ("journal", ("journalctl", "-u", unit, "--no-pager", "-n", "30", "-o", "short-iso")),
        ("manager", ("journalctl", "_PID=1", "--since=-1min", "--grep=" + re.escape(unit),
                     "--no-pager", "-n", "30", "-o", "short-iso")),
    )
    for name, query in queries:
        try:
            remaining = deadline - time.monotonic()
            require(remaining > 0, "diagnostic deadline reached")
            # Bypass command(): diagnostics must not recursively diagnose themselves.
            result = subprocess.run(query, check=False, text=True, stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE, timeout=min(2, remaining))
            snapshot[name] = dict(returncode=result.returncode,
                                 stdout=diagnostic_text(result.stdout, args), stderr=diagnostic_text(result.stderr, args))
        except BaseException as error:
            snapshot[name] = dict(error_type=type(error).__name__, error=diagnostic_text(str(error), args))
    show = snapshot["show"]
    snapshot["properties"] = dict(line.split("=", 1) for line in show.get("stdout", {}).get("text", "").splitlines() if "=" in line)
    snapshot["unit_presence"] = ("absent" if snapshot["properties"].get("LoadState") == "not-found" else
                                 "present" if show.get("returncode") == 0 and snapshot["properties"].get("LoadState") else "unknown")
    return snapshot


def command_failure(args, failure):
    global _diagnostic_args
    if _evidence_base is None:
        return
    try:
        _diagnostic_args += tuple(args)
        units = {_evidence_base.name + "-" + case + ".service": case for case in CASES}
        unit = next((arg for arg in args if arg in units), None)
        intent = "setup"
        try:
            intent = json.loads((_evidence_base / "fixture.json").read_text())["intent"]
        except (OSError, ValueError, KeyError):
            pass
        associated = unit or (intent.removeprefix("start:") if intent.removeprefix("start:") in units else None)
        record = dict(timestamp=datetime.now(timezone.utc).isoformat(),
                      executable=diagnostic_text(args[0], args)["text"],
                      command=diagnostic_text(shlex.join(args), args),
                      returncode=getattr(failure, "returncode", None), error_type=type(failure).__name__,
                      error=diagnostic_text(str(failure), args) if isinstance(failure, BaseException) else None,
                      scenario=units.get(associated, "setup"), unit=associated,
                      stdout=diagnostic_text(getattr(failure, "stdout", None), args),
                      stderr=diagnostic_text(getattr(failure, "stderr", None), args))
        path = _evidence_base / ("command-failure-" + uuid.uuid4().hex + ".json")
        save(path, record)
        if Path(args[0]).name == "systemd-run" and unit:
            record["systemd"] = systemd_failure_snapshot(unit, args)
            output = "\n".join([record[stream]["text"] for stream in ("stdout", "stderr")] +
                [record["systemd"][name]["stdout"]["text"] for name in ("show", "journal", "manager")
                 if record["systemd"][name].get("returncode") == 0])
            record["classification"] = failure_classification(record["systemd"], output)
            save(path, record)
    except BaseException:
        # Best-effort diagnostics must never replace the original command outcome.
        pass


def fixture_path(value):
    path = Path(value)
    require(path.parent == Path("/var/tmp") and re.fullmatch(PREFIX + r"[0-9a-f]{32}", path.name)
            and path == path.resolve(), "not an isolated qualification directory")
    if path.exists():
        require(path.is_dir() and path.stat().st_uid == 0 and not path.stat().st_mode & 0o022,
                "fixture directory must be administrator-owned and non-writable")
    return path


def wait_for(predicate, seconds=15):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if _budget_check:
            _budget_check()
        value = predicate()
        if value:
            return value
        time.sleep(0.02)
    raise TimeoutError("qualification condition did not complete")


def save(path, value):
    # Persist both contents and rename before acquiring the resource they describe.
    temporary = path.with_name(path.name + ".new")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o644)
    with os.fdopen(fd, "w") as handle:
        os.fchmod(handle.fileno(), 0o644)
        handle.write(json.dumps(value, indent=2) + "\n")
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)
    sync_directory(path.parent)


def sync_directory(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def trusted_json(path):
    info = path.lstat()
    require(stat.S_ISREG(info.st_mode) and info.st_uid == 0 and not info.st_mode & 0o022,
            f"untrusted fixture record: {path}")
    return json.loads(path.read_text())


def file_identity(path):
    info = path.lstat()
    require(stat.S_ISREG(info.st_mode) and info.st_uid == 0 and not info.st_mode & 0o022
            and info.st_nlink == 1, "untrusted fixture image")
    return dict(device=info.st_dev, inode=info.st_ino)


def recovery_identity(base):
    identity = trusted_json(base / "identity.json")
    info = base.stat()
    require(identity["base"] == str(base) and identity["directory"] == [info.st_dev, info.st_ino]
            and identity["token"] == base.name.removeprefix(PREFIX)
            and str(uuid.UUID(identity["uuid"])) == identity["uuid"], "foreign fixture identity")
    return identity


@contextmanager
def fixture_lock(base):
    import fcntl
    fd = os.open(base / "fixture.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        info = os.fstat(fd)
        require(stat.S_ISREG(info.st_mode) and info.st_uid == 0 and not info.st_mode & 0o077,
                "untrusted fixture lock")
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)


def resource_budget(base):
    capacity = os.statvfs(base)
    require(capacity.f_bavail * capacity.f_frsize > HOST_RESERVE, "backing capacity below 70 GiB")
    image = base / "ext4.img"
    if image.exists():
        file_identity(image)
        require(image.stat().st_blocks * 512 <= MAX_ALLOCATED, "fixture allocation exceeded 128 MiB")


def format_image(base, identity):
    image = base / "ext4.img"
    resource_budget(base)
    with image.open("xb") as handle:
        handle.truncate(IMAGE_BYTES)
        handle.flush()
        os.fsync(handle.fileno())
    identity["image"] = file_identity(image)
    save(base / "identity.json", identity)
    command("mkfs.ext4", "-q", "-F", "-b", "4096", "-T", "largefile4", "-m", "0",
            "-J", "size=16", "-E", "lazy_itable_init=0,lazy_journal_init=0,nodiscard",
            "-U", identity["uuid"], image)
    resource_budget(base)


def properties(unit):
    result = command("systemctl", "show", unit, "-p",
                     "Id,LoadState,ActiveState,SubState,MainPID,ControlGroup,Result,ExecMainStatus,Restart,"
                     "Transient,Description,InvocationID,User")
    return dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)


def completed(unit):
    info = properties(unit)
    return info.get("ActiveState") in ("failed", "inactive") or info.get("SubState") == "exited"


def verified_unit(base, identity, unit):
    require(unit in [base.name + "-" + name + ".service" for name in CASES], "foreign unit name")
    info = properties(unit)
    if info.get("LoadState") == "not-found":
        return None
    require(info.get("Id") == unit and info.get("Transient") == "yes"
            and info.get("Description") == "storage-qualification:" + identity["token"]
            and info.get("User") == identity["user"] and info.get("Restart") == "no",
            "foreign unit identity; refusing signal/stop")
    require(info.get("ControlGroup") in ("", "/system.slice/" + unit), "foreign fixture cgroup")
    return info


def signal_main(base, identity, unit, sig, invocation=None):
    info = verified_unit(base, identity, unit)
    require(info and info.get("ActiveState") == "active" and int(info.get("MainPID", "0")) > 1,
            "FIXTURE_TARGET_DISAPPEARED: no active main process")
    require(info.get("InvocationID") and (invocation is None or info["InvocationID"] == invocation),
            "FIXTURE_TARGET_CHANGED: invocation mismatch")
    # The manager resolves its owned process; no PID from `show` is ever signalled.
    result = command("systemctl", "kill", "--kill-whom=main", "--signal=" + sig, unit, check=False)
    after = verified_unit(base, identity, unit)
    require(after and after.get("ActiveState") == "active" and int(after.get("MainPID", "0")) > 1
            and after.get("InvocationID") == info["InvocationID"],
            "FIXTURE_TARGET_DISAPPEARED: unit exited during signal delivery")
    require(result.returncode == 0, f"FIXTURE_SIGNAL_FAILED: {sig}: {result.stderr}")
    return info["InvocationID"]


@contextmanager
def suspended(base, identity, unit):
    invocation = None
    try:
        # Finally is established before delivery, including an interrupted STOP command.
        invocation = signal_main(base, identity, unit, "STOP")
        yield
    finally:
        try:
            signal_main(base, identity, unit, "CONT", invocation)
        except BaseException:
            # CONT failure cannot leave a live fixture frozen until manual recovery.
            stop_unit(base, identity, unit)
            raise


def stop_unit(base, identity, unit):
    info = verified_unit(base, identity, unit)
    if info is None:
        return
    group = info.get("ControlGroup")
    if info.get("ActiveState") not in ("inactive", "failed"):
        command("systemctl", "kill", "--kill-whom=all", "--signal=CONT", unit, check=False)
        command("systemctl", "stop", unit, check=False)
    after = verified_unit(base, identity, unit)
    require(after is None or after.get("ActiveState") in ("inactive", "failed"), "fixture service still active")
    if group:
        import linux_collector as collector
        require(not collector.cgroup_processes(group), "fixture cgroup still occupied")


def fixture_loops(base, identity):
    image = base / "ext4.img"
    if identity.get("image"):
        require(identity["image"] == file_identity(image), "fixture backing inode changed")
    devices = json.loads(command("losetup", "--json", "--list", "--output",
                                "NAME,BACK-FILE,BACK-INO,BACK-MAJ:MIN").stdout)["loopdevices"]
    matches = []
    for device in devices:
        recorded = identity.get("image")
        same_inode = recorded and device.get("back-ino") == recorded["inode"] and device.get("back-maj:min") == (
            f"{os.major(recorded['device'])}:{os.minor(recorded['device'])}")
        require(not same_inode or device.get("back-file") == str(image), "fixture backing path changed")
        if device.get("back-file") != str(image):
            continue
        require(identity.get("image") == file_identity(image), "fixture backing inode changed")
        require(int(device["back-ino"]) == identity["image"]["inode"]
                and device["back-maj:min"] == f"{os.major(identity['image']['device'])}:{os.minor(identity['image']['device'])}"
                and re.fullmatch(r"/dev/loop[0-9]+", device["name"]), "foreign loop backing identity")
        matches.append(device["name"])
    return matches


def fixture_mount(base, identity):
    hot = base / "hot"
    require(hot == hot.resolve(), "symlink fixture mount")
    result = command("findmnt", "--json", "-M", hot, "-o", "TARGET,SOURCE,FSTYPE,UUID,MAJ:MIN", check=False)
    require(result.returncode in (0, 1), "mount inspection failed")
    if result.returncode == 1:
        return None
    mounts = json.loads(result.stdout)["filesystems"]
    require(len(mounts) == 1, "ambiguous fixture mount")
    mount = mounts[0]
    loops = fixture_loops(base, identity)
    require(mount["target"] == str(hot) and mount["uuid"] == identity["uuid"]
            and mount["fstype"] == "ext4" and mount["source"] in loops,
            "foreign filesystem at fixture mount; refusing operation")
    device = os.stat(mount["source"])
    require(stat.S_ISBLK(device.st_mode) and mount["maj:min"] == f"{os.major(device.st_rdev)}:{os.minor(device.st_rdev)}",
            "fixture mount device mismatch")
    return mount


def fixture_worker(action, filename):
    import linux_collector as collector
    require(os.geteuid() != 0, "fixture workers must be unprivileged")
    base = fixture_path(Path(filename).parent)
    collector.linux_storage.load_config(filename)
    config = collector.configuration(Path(filename))
    for key in (*collector.ROOT_KEYS, "hot_root"):
        require(collector.linux_storage.checked_path(config[key]).is_relative_to(base), "foreign fixture storage path")
    require(config["service_unit"].startswith(base.name + "-"), "foreign fixture service")
    os.environ.update(COLLECTOR_CONFIG=filename, MICROSTRUCTURE_ROLE="COLLECTOR")
    if action == "admit":
        try:
            report = collector.linux_storage.health(collector.linux_storage.deployment_config(), probe=True)
        except (ValueError, OSError) as error:
            report = dict(result="FAIL", reason=getattr(error, "reason", "STORAGE_CHECK_FAILED"), detail=str(error))
        collector.atomic_save(Path(config["runtime_root"]) / "admission.json", report)
        return 0 if report["result"] == "PASS" else 1
    if action == "probe":
        runtime = Path(config["runtime_root"])
        collector.atomic_save(runtime / "probe-ready.json", {"pid": os.getpid()})
        wait_for(lambda: (runtime / "release-probe").exists(), seconds=10)
        os.execv(config["python"], [config["python"], "-B",
                 str(REPO / "backtest/discovery/data/linux_storage.py"), "--probe"])
    if action == "driver":
        runtime = Path(config["runtime_root"])
        run = Path(config["factual_root"]) / config["run_id"]
        run.mkdir()
        (run / "synthetic-only.txt").write_text("no market data\n")
        # Escaped process group still belongs to the real service cgroup.
        child = subprocess.Popen([config["python"], "-B", "-c",
            "import signal,time; signal.signal(signal.SIGTERM,signal.SIG_IGN); time.sleep(60)"],
            start_new_session=True)
        collector.atomic_save(runtime / "driver-ready.json", {"pid": os.getpid(), "grandchild": child.pid})
        signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
        wait_for(lambda: (runtime / "finish-driver").exists(), seconds=60)
        return 0
    require(action in ("run", "race"), "unknown fixture worker action")
    # Deliberately exclude Node, chrony and exchange profiles from this storage fixture.
    # The real host deployment preflight remains a separate acceptance gate.
    collector.preflight = lambda c: dict(result="PASS", scope="storage fixture only",
        storage=collector.linux_storage.health(collector.linux_storage.deployment_config()))
    collector.command = lambda c, operation: [c["python"], "-B", str(HERE), "driver", filename]
    if action == "race":
        supervise = collector.supervise
        def gated_probe(args, **kwargs):
            kwargs["storage_command"] = [config["python"], "-B", str(HERE), "probe", filename]
            return supervise(args, **kwargs)
        collector.supervise = gated_probe
    return collector.run(config)


def cleanup(base):
    """Recovery uses durable identity, not a possibly incomplete progress manifest."""
    base = fixture_path(base)
    with fixture_lock(base), diagnostic_scope(base):
        interruptions = []
        try:
            with cleanup_signals(interruptions):
                cleanup_resources(base)
            require(not interruptions, "recovery interrupted: " + ", ".join(interruptions))
        except BaseException as error:
            # Keep the prior run verdict/diagnostics when recovery itself fails.
            save(base / "recovery-failure.json", dict(result="FAIL", error=diagnostic_text(str(error))["text"]))
            raise


@contextmanager
def cleanup_signals(interruptions):
    # Record repeated interrupts without abandoning teardown; the watchdog still kills.
    def record(sig, _):
        interruptions.append(signal.Signals(sig).name)
    previous = {sig: signal.signal(sig, record) for sig in (signal.SIGINT, signal.SIGTERM)}
    try:
        yield
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def cleanup_resources(base):
    identity = recovery_identity(base)
    errors = []
    for name in CASES:
        unit = base.name + "-" + name + ".service"
        try:
            stop_unit(base, identity, unit)
        except Exception as error:
            errors.append(diagnostic_text(f"{unit}: {error}")["text"])
        try:
            journal = command("journalctl", "-u", unit, "--no-pager", "-n", "2000", check=False)
            require(journal.returncode == 0, "journal collection failed: " + journal.stderr)
            # Each recovery preserves its own snapshot, including after journal rotation.
            if journal.stdout:
                save(base / (unit + ".journal-" + uuid.uuid4().hex + ".json"),
                     dict(**diagnostic_text(journal.stdout), tail_limit=2000))
        except Exception as error:
            errors.append(diagnostic_text(f"{unit} journal: {error}")["text"])
    try:
        # Never detach storage while a fixture service might still be using it.
        require(not errors, "service teardown/evidence unresolved")
        if fixture_mount(base, identity):
            command("umount", base / "hot")
        require(fixture_mount(base, identity) is None, "fixture mount still present")
        for loop in fixture_loops(base, identity):
            result = command("findmnt", "-rn", "-S", loop, check=False)
            require(result.returncode == 1 and not result.stdout, "fixture device mounted elsewhere or inspection failed")
            require(loop in fixture_loops(base, identity), "loop identity changed before detach")
            command("losetup", "--detach", loop)
        require(not fixture_loops(base, identity), "fixture loop mapping still present")
    except Exception as error:
        errors.append(diagnostic_text(str(error))["text"])
    save(base / "cleanup.json", dict(result="FAIL" if errors else "PASS", errors=errors,
                                    evidence_retained=str(base)))
    require(not errors, "cleanup unresolved: " + "; ".join(errors))


@contextmanager
def resources(base, identity):
    global _budget_check
    with fixture_lock(base), diagnostic_scope(base):
        save(base / "identity.json", identity)
        result = dict(result="FAIL", scope="disposable ext4/systemd; fsync integration NOT RUN")
        _budget_check = lambda: resource_budget(base)
        try:
            yield
            result["result"] = "PASS"
        except BaseException as error:
            for key, value in (("error", f"{type(error).__name__}: {error}"), ("traceback", traceback.format_exc())):
                safe = diagnostic_text(value, getattr(error, "cmd", ()))
                result[key], result[key + "_truncated"] = safe["text"], safe["truncated"]
            raise
        finally:
            _budget_check = None
            interruptions = []
            try:
                with cleanup_signals(interruptions):
                    cleanup_resources(base)
            except BaseException as error:
                result.update(result="FAIL", cleanup_error=diagnostic_text(f"{type(error).__name__}: {error}")["text"])
                raise
            finally:
                if interruptions:
                    result.update(result="FAIL", cleanup_interruptions=interruptions)
                save(base / "result.json", result)
        require(result["result"] == "PASS", "qualification interrupted during teardown")


@contextmanager
def execution_deadline():
    def interrupt(sig, _):
        raise RuntimeError("qualification interrupted: " + signal.Signals(sig).name)
    signals = (signal.SIGINT, signal.SIGTERM, signal.SIGALRM)
    previous = {sig: signal.signal(sig, interrupt) for sig in signals}
    signal.alarm(EXECUTION_SECONDS)
    try:
        yield
    finally:
        signal.alarm(0)
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def qualification(user_name, reader_name):
    import grp
    import pwd
    import psutil
    import linux_collector as collector
    user, readers = pwd.getpwnam(user_name), grp.getgrnam(reader_name)
    require(user.pw_uid != 0 and user.pw_gid != readers.gr_gid, "existing distinct unprivileged identity required")
    require(not any(p.uids().real == user.pw_uid for p in psutil.process_iter()),
            "test identity already has processes; reserve an idle identity before proceeding")
    require(Path("/run/systemd/system").is_dir(), "real systemd system manager required")
    require(not REPO.is_relative_to(Path("/home")) and not REPO.is_relative_to(Path("/root")),
            "use administrator-owned source outside ProtectHome paths")
    require(all(re.fullmatch(r"[A-Za-z0-9_./-]+", str(path)) for path in (REPO, sys.executable)),
            "fixture source/interpreter paths must not contain whitespace or systemd specifiers")
    git = ("git", "-c", f"safe.directory={REPO}", "-C", REPO)
    require(not command(*git, "status", "--porcelain").stdout, "clean committed checkout required")
    require(REPO.stat().st_uid == 0 and not REPO.stat().st_mode & 0o022, "administrator-owned source required")
    require(os.statvfs("/var/tmp").f_bavail * os.statvfs("/var/tmp").f_frsize > 70 * 1024**3,
            "70 GiB available fixture capacity required; no low-space stress test")
    base = fixture_path(Path("/var/tmp") / (PREFIX + uuid.uuid4().hex))
    base.mkdir(mode=0o755)
    base.chmod(0o755)
    sync_directory(base.parent)
    info = base.stat()
    identity = dict(base=str(base), directory=[info.st_dev, info.st_ino], token=base.name.removeprefix(PREFIX),
                    uuid=str(uuid.uuid4()), user=user_name, image=None)
    state = dict(uuid=identity["uuid"], units=[], loop=None, intent="create-image")
    print(f"EVIDENCE={base}", flush=True)
    with resources(base, identity):
        save(base / "fixture.json", state)
        hot = base / "hot"
        hot.mkdir(mode=0o000)
        image = base / "ext4.img"
        format_image(base, identity)
        state["intent"] = "attach-loop"
        save(base / "fixture.json", state)
        state["loop"] = command("losetup", "--find", "--show", image).stdout.strip()
        require(fixture_loops(base, identity) == [state["loop"]], "ambiguous attached fixture loop")
        state["intent"] = "mount"
        save(base / "fixture.json", state)
        command("udevadm", "settle", "--timeout=10")
        wait_for(lambda: (Path("/dev/disk/by-uuid") / state["uuid"]).exists())
        command("mount", "-t", "ext4", "-o", "nosuid,nodev", state["loop"], hot)
        require(fixture_mount(base, identity), "fixture mount missing")
        capacity = os.statvfs(hot)
        require(capacity.f_bavail * capacity.f_frsize >= 55 * 1024**3,
                "less than 5 GiB headroom above real 50 GiB admission floor")
        hot.chmod(0o755)
        for name, mode, gid in (("factual", 0o700, user.pw_gid), ("staging", 0o700, user.pw_gid),
                                ("published", 0o750, readers.gr_gid)):
            path = hot / name
            path.mkdir(mode=mode)
            path.chmod(mode)
            os.chown(path, user.pw_uid, gid)
        mount_unit = command("systemd-escape", "--path", "--suffix=mount", hot).stdout.strip()
        wait_for(lambda: properties(mount_unit).get("ActiveState") == "active")

        def start(name, action, **changes):
            runtime, temporary = base / (name + "-runtime"), base / (name + "-tmp")
            for path in (runtime, temporary):
                path.mkdir(mode=0o700)
                os.chown(path, user.pw_uid, user.pw_gid)
            unit = base.name + "-" + name + ".service"
            config = json.loads((REPO / "deploy/linux/collector.example.json").read_text())
            config.update(run_id=name, expected_commit=command(*git, "rev-parse", "HEAD").stdout.strip(),
                service_user=user_name, service_group=grp.getgrgid(user.pw_gid).gr_name, research_group=reader_name,
                hot_root=str(hot), hot_uuid=state["uuid"], runtime_root=str(runtime), temporary_root=str(temporary),
                factual_root=str(hot / "factual"), staging_root=str(hot / "staging"), dataset_root=str(hot / "published"),
                python=sys.executable, service_unit=unit, shutdown_seconds=1)
            config.update(changes)
            filename = base / (name + ".json")
            save(filename, config)
            state["units"].append(unit)
            state["intent"] = "start:" + unit
            save(base / "fixture.json", state)
            require(properties(unit).get("LoadState") == "not-found", "fixture unit name already exists")
            props = [f"Description=storage-qualification:{identity['token']}",
                f"User={user_name}", f"Group={config['service_group']}", "Type=exec", "Restart=no",
                "KillMode=mixed", "TimeoutStopSec=10s", "RuntimeMaxSec=45s", "UMask=0077",
                "TasksMax=16", "LimitFSIZE=1M", "StandardOutput=null", "StandardError=journal",
                "ProtectSystem=strict", "ProtectHome=yes", "ProtectControlGroups=yes", "Delegate=no",
                "NoNewPrivileges=yes", "RestrictAddressFamilies=AF_UNIX", f"WorkingDirectory={REPO}",
                f"ReadWritePaths={runtime} {temporary} {hot}", f"RequiresMountsFor={hot}",
                f"BindsTo={mount_unit}", f"After={mount_unit}", f"AssertPathIsMountPoint={hot}",
                f"Environment=COLLECTOR_CONFIG={filename} MICROSTRUCTURE_ROLE=COLLECTOR PYTHONDONTWRITEBYTECODE=1",
                f"ExecStopPost={sys.executable} -B {REPO}/runtime/scripts/linux_collector.py finalize --config {filename}"]
            if action == "admit":
                # Retain successful short-lived units until their exit status is inspected.
                props.append("RemainAfterExit=yes")
            command("systemd-run", "--unit", unit, *[arg for prop in props for arg in ("-p", prop)],
                    sys.executable, "-B", HERE, action, filename)
            return unit, runtime

        for name, reason, changes in (("valid", None, {}),
                ("wrong-uuid", "STORAGE_UUID_MISMATCH", {"hot_uuid": str(uuid.uuid4())}),
                ("missing", "STORAGE_MOUNT_MISSING", {"hot_root": str(base / "missing")})):
            unit, runtime = start(name, "admit", **changes)
            wait_for(lambda: completed(unit))
            report = json.loads((runtime / "admission.json").read_text())
            passed = report["result"] == "PASS"
            require(passed == (name == "valid"), f"incorrect admission result: {name}")
            require(report.get("reason") == reason, f"incorrect admission reason: {name}")
            require((properties(unit).get("ExecMainStatus") == "0") == passed, "admission exit mismatch")

        def dead(pid):
            try:
                return psutil.Process(pid).status() == psutil.STATUS_ZOMBIE
            except psutil.NoSuchProcess:
                return True

        for name in ("readonly", "race", "mount-loss"):
            unit, runtime = start(name, "race" if name == "race" else "run")
            wait_for(lambda: (runtime / "driver-ready.json").exists())
            driver = json.loads((runtime / "driver-ready.json").read_text())
            wait_for(lambda: (runtime / "active.json").exists())
            attempt = runtime / json.loads((runtime / "active.json").read_text())["attempt"]
            group = properties(unit)["ControlGroup"]
            if name == "race":
                wait_for(lambda: (runtime / "probe-ready.json").exists())
                probe = json.loads((runtime / "probe-ready.json").read_text())["pid"]
                with suspended(base, identity, unit):
                    require(fixture_mount(base, identity), "fixture mount missing before fault")
                    command("mount", "-o", "remount,ro", hot)
                    (runtime / "release-probe").touch()
                    (runtime / "finish-driver").touch()
                    wait_for(lambda: dead(probe) and dead(driver["pid"]))
            else:
                wait_for(lambda: (attempt / "storage-health.json").exists())
                require(fixture_mount(base, identity), "fixture mount missing before fault")
                if name == "readonly":
                    command("mount", "-o", "remount,ro", hot)
                else:
                    command("systemctl", "stop", mount_unit)
            wait_for(lambda: completed(unit), seconds=20)
            receipt = json.loads((attempt / "lifecycle.json").read_text())
            external = json.loads((attempt / "external-terminal.json").read_text())
            require(receipt["status"] == "FAIL" and receipt["exit_code"] != 0, "unexpected successful lifecycle")
            require(external["final_verdict"] == "FAIL", "missing external failure")
            if name != "mount-loss":
                require(receipt["storage_failure"] == external["classification"] == "STORAGE_READ_ONLY", "lost storage failure")
                require(json.loads((attempt / "storage-health.json").read_text())["reason"] == "STORAGE_READ_ONLY", "lost probe receipt")
            require(not collector.cgroup_processes(group) and dead(driver["grandchild"]), "cgroup child leaked")
            require(properties(unit)["Restart"] == "no", "fixture restarted")
            if name != "mount-loss":
                require(fixture_mount(base, identity), "fixture mount missing before restore")
                command("mount", "-o", "remount,rw", hot)
            else:
                require(not command("findmnt", "-rn", "-M", hot, check=False).stdout, "fixture mount still present")
                denied = command("runuser", "-u", user_name, "--", sys.executable, "-B", "-c",
                    "import pathlib,sys; (pathlib.Path(sys.argv[1])/'factual').mkdir()", hot, check=False)
                require(denied.returncode != 0 and "PermissionError" in denied.stderr, "fallback create was not denied")
                require(not list(hot.iterdir()) and hot.stat().st_mode & 0o777 == 0, "underlying fixture changed")
                require(fixture_loops(base, identity) == [state["loop"]], "fixture loop changed before remount")
                command("mount", "-t", "ext4", "-o", "nosuid,nodev", state["loop"], hot)
        require(not list(hot.rglob("*certificate*")), "fixture created a certificate")
        resource_budget(base)
    return base


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("qualify", "cleanup", "admit", "run", "race", "driver", "probe"))
    parser.add_argument("path", nargs="?")
    parser.add_argument("--execute", action="store_true", help="requires separate privileged-test approval")
    parser.add_argument("--user")
    parser.add_argument("--research-group")
    args = parser.parse_args()
    if args.action in ("qualify", "cleanup"):
        require(args.execute and sys.platform == "linux" and os.geteuid() == 0,
                "STOP: explicit --execute, Linux root, and separate approval required")
        with execution_deadline():
            if args.action == "cleanup":
                cleanup(args.path)
            else:
                require(args.user and args.research_group, "existing --user and --research-group required")
                print(qualification(args.user, args.research_group))
        return 0
    return fixture_worker(args.action, args.path)


if __name__ == "__main__":
    raise SystemExit(main())

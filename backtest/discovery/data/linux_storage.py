"""Linux deployment storage admission; no market-data or certification authority."""
import errno
from functools import lru_cache
import json
import os
from pathlib import Path
import re
import stat
import sys
import time

ROOT_KEYS = ("factual_root", "staging_root", "dataset_root")
DEFAULT_CONFIG = Path("/etc/microstructure/collector.json")
CHECK_SECONDS = 5


class StorageBlocked(ValueError):
    def __init__(self, reason, detail):
        self.reason = reason
        super().__init__(f"{reason}: {detail}")


def require(ok, reason, detail):
    if not ok:
        raise StorageBlocked(reason, detail)


def checked_path(value):
    path = Path(value)
    require(path.is_absolute() and ".." not in path.parts, "STORAGE_PATH_INVALID", str(path))
    for part in (path, *path.parents):
        require(not part.is_symlink(), "STORAGE_PATH_ESCAPE", str(part))
    return path


def validate_config(config):
    require(isinstance(config.get("hot_uuid"), str) and bool(re.fullmatch(
        r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", config["hot_uuid"])),
        "STORAGE_CONFIG_INVALID", "expected filesystem UUID required")
    require(config.get("hot_fstype") == "ext4", "STORAGE_CONFIG_INVALID", "only ext4 is qualified")
    for key in ("hot_root", *ROOT_KEYS):
        checked_path(config[key])


@lru_cache(maxsize=1)
def load_config(filename):
    path = checked_path(filename)
    info = path.stat()
    require(stat.S_ISREG(info.st_mode) and info.st_uid == 0 and not info.st_mode & 0o022,
            "STORAGE_CONFIG_INVALID", "administrator-owned configuration required")
    require(not os.access(path.parent, os.W_OK), "STORAGE_CONFIG_INVALID", "configuration parent is writable")
    config = json.loads(path.read_text())
    validate_config(config)
    return config


def deployment_config():
    filename = os.environ.get("COLLECTOR_CONFIG")
    enabled = (filename or os.environ.get("MICROSTRUCTURE_MANAGED_LINUX") == "1" or DEFAULT_CONFIG.exists()
               or sys.platform == "linux" and os.environ.get("MICROSTRUCTURE_ROLE") == "COLLECTOR")
    if not enabled:
        return None  # Historical undeployed workstations and synthetic fixtures.
    require(sys.platform == "linux", "STORAGE_PLATFORM_INVALID", "configured storage requires Linux")
    return load_config(filename or str(DEFAULT_CONFIG))


def mount_table():
    # Kernel mount IDs distinguish nested/bind mounts even on the same device.
    def unescape(value):
        return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), value)
    result = []
    for line in Path("/proc/self/mountinfo").read_text().splitlines():
        fields = line.split()
        split = fields.index("-")
        result.append(dict(id=fields[0], device=fields[2], root=unescape(fields[3]),
                           target=unescape(fields[4]), options=set(fields[5].split(",")),
                           fstype=fields[split+1], super_options=set(fields[split+3].split(","))))
    return result


def minimum_free_bytes():
    repo = Path(__file__).resolve().parents[3]
    trade = json.loads((repo / "runtime/config/research-first-capture-v2.json").read_text())
    l2 = json.loads((repo / "runtime/config/l2-research-capture-v1.json").read_text())
    return max(trade["disk"]["minimum_free_bytes"], l2.get("storage", {}).get("minimum_free_bytes", 5 * 1024**3))


def checked_data_path(path, hot, device, mounts, mount_id):
    path = checked_path(path)
    require(path != hot and path.is_relative_to(hot), "STORAGE_PATH_ESCAPE", str(path))
    matching = [m for m in mounts if path.is_relative_to(Path(m["target"]))]
    nearest = max(matching, key=lambda m: len(Path(m["target"]).parts))
    require(nearest["id"] == mount_id, "STORAGE_PATH_DEVICE", f"unexpected submount: {path}")
    existing = path
    while not existing.exists():
        existing = existing.parent
    require(existing.stat().st_dev == device, "STORAGE_PATH_DEVICE", str(existing))
    return path


def io_failure(error, operation="IO"):
    reason = {errno.EROFS: "STORAGE_READ_ONLY", errno.ENOSPC: "STORAGE_CAPACITY_LOW",
              errno.EDQUOT: "STORAGE_CAPACITY_LOW", errno.ENODEV: "STORAGE_DEVICE_LOST",
              errno.ENXIO: "STORAGE_DEVICE_LOST", errno.EACCES: "STORAGE_PATH_UNWRITABLE",
              errno.EPERM: "STORAGE_PATH_UNWRITABLE"}.get(error.errno, f"STORAGE_{operation}_FAILED")
    return StorageBlocked(reason, str(error))


def health(config, paths=(), *, probe=False):
    """Read-only admission unless probe=True; caller bounds blocking kernel I/O."""
    try:
        return _health(config, paths, probe=probe)
    except OSError as error:
        raise io_failure(error) from error


def _health(config, paths, *, probe):
    import grp
    import pwd
    validate_config(config)
    hot = checked_path(config["hot_root"])
    mounts = mount_table()
    exact = [m for m in mounts if m["target"] == str(hot)]
    require(len(exact) == 1, "STORAGE_MOUNT_MISSING", str(hot))
    mount = exact[0]
    require(mount["root"] == "/", "STORAGE_IDENTITY_CHANGED", "filesystem root required, not a bind subtree")
    require(mount["fstype"] == config["hot_fstype"], "STORAGE_FSTYPE_MISMATCH", mount["fstype"])
    require(all("rw" in options and "ro" not in options for options in (mount["options"], mount["super_options"])),
            "STORAGE_READ_ONLY", str(hot))
    major, minor = map(int, mount["device"].split(":"))
    device = os.makedev(major, minor)
    uuid_path = Path("/dev/disk/by-uuid") / config["hot_uuid"]
    require(uuid_path.exists(), "STORAGE_UUID_MISMATCH", "expected UUID device unavailable")
    block = uuid_path.stat()
    require(stat.S_ISBLK(block.st_mode) and block.st_rdev == device,
            "STORAGE_UUID_MISMATCH", "mounted device differs from expected UUID")
    require(Path(f"/sys/dev/block/{major}:{minor}").exists(), "STORAGE_DEVICE_LOST", mount["device"])
    require(hot.stat().st_dev == device, "STORAGE_IDENTITY_CHANGED", str(hot))
    user = pwd.getpwnam(config["service_user"]).pw_uid
    group = grp.getgrnam(config["service_group"]).gr_gid
    readers = grp.getgrnam(config["research_group"]).gr_gid
    require(os.geteuid() == user != 0 and os.getegid() == group and group != readers,
            "STORAGE_SERVICE_IDENTITY", "dedicated non-root service user/group required")
    hot_info = hot.stat()
    require(hot_info.st_uid == 0 and not hot_info.st_mode & 0o022 and not os.access(hot, os.W_OK),
            "STORAGE_MOUNT_PERMISSIONS", "mounted root must be administrator-owned and non-writable to service")
    roots = []
    for key in ROOT_KEYS:
        root = checked_data_path(config[key], hot, device, mounts, mount["id"])
        require(root.is_dir() and os.access(root, os.R_OK | os.W_OK | os.X_OK), "STORAGE_PATH_UNWRITABLE", str(root))
        info = root.stat()
        require(info.st_uid == user and info.st_gid == (readers if key == "dataset_root" else group)
                and stat.S_IMODE(info.st_mode) == (0o750 if key == "dataset_root" else 0o700),
                "STORAGE_PATH_PERMISSIONS", str(root))
        roots.append(root)
    require(all(not a.is_relative_to(b) and not b.is_relative_to(a) for i, a in enumerate(roots) for b in roots[i+1:]),
            "STORAGE_PATH_INVALID", "data roots overlap")
    for path in paths:
        target = checked_data_path(path, hot, device, mounts, mount["id"])
        require(any(target.is_relative_to(root) for root in roots), "STORAGE_PATH_ESCAPE", str(target))
    capacity = os.statvfs(hot)
    require(not capacity.f_flag & os.ST_RDONLY, "STORAGE_READ_ONLY", str(hot))
    free = capacity.f_bavail * capacity.f_frsize
    reserve = minimum_free_bytes()
    require(capacity.f_blocks > 0 and free >= reserve and capacity.f_favail > 0,
            "STORAGE_CAPACITY_LOW", f"available={free}, reserve={reserve}, inodes={capacity.f_favail}")
    if probe:
        write_probe(roots[0], device)
    return dict(result="PASS", mount_id=mount["id"], device=mount["device"], uuid=config["hot_uuid"],
                fstype=mount["fstype"], free_bytes=free, minimum_free_bytes=reserve)


def write_probe(root, device):
    # Directory FD pins the verified filesystem across rename/unmount; no fallback probe.
    directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    name = f".storage-health-{os.getpid()}-{os.urandom(8).hex()}"
    created = False
    try:
        require(os.fstat(directory).st_dev == device, "STORAGE_IDENTITY_CHANGED", str(root))
        fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=directory)
        created = True
        try:
            try:
                require(os.write(fd, b"storage-health\n") == 15, "STORAGE_WRITE_FAILED", "short write")
            except OSError as error:
                raise io_failure(error, "WRITE") from error
            try:
                os.fsync(fd)
                os.fsync(directory)
            except OSError as error:
                raise io_failure(error, "FSYNC") from error
        finally:
            os.close(fd)
    finally:
        try:
            if created:
                os.unlink(name, dir_fd=directory)
                try:
                    os.fsync(directory)
                except OSError as error:
                    raise io_failure(error, "FSYNC") from error
        finally:
            os.close(directory)


_last_health = None


def admit_paths(paths, *, fresh=False):
    """Shared writer boundary; expensive identity/capacity check at most once/5s."""
    global _last_health
    config = deployment_config()
    if config is None:
        return
    now = time.monotonic()
    if fresh or _last_health is None or now - _last_health[0] >= CHECK_SECONDS:
        report = health(config, paths)
        _last_health = (now, report, mount_table())
    _, report, mounts = _last_health
    major, minor = map(int, report["device"].split(":"))
    for path in paths:
        target = checked_data_path(path, Path(config["hot_root"]), os.makedev(major, minor), mounts, report["mount_id"])
        require(any(target.is_relative_to(Path(config[key])) for key in ROOT_KEYS), "STORAGE_PATH_ESCAPE", str(target))


if __name__ == "__main__":
    try:
        config = deployment_config()
        require(config is not None, "STORAGE_CONFIG_INVALID", "deployment configuration required")
        print(json.dumps(health(config, probe="--probe" in sys.argv)))
    except (ValueError, OSError, KeyError) as error:
        print(json.dumps(dict(result="FAIL", reason=getattr(error, "reason", "STORAGE_CHECK_FAILED"), detail=str(error))))
        raise SystemExit(1)

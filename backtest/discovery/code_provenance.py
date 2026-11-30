"""Personal research code versions, not recursive source-file attestation."""
from contextvars import ContextVar
from functools import wraps
from importlib import metadata
import hashlib
import os
from pathlib import Path
import re
import subprocess

from .models import CodeIdentity
from .validation import DiscoveryValidationError

_operation_code = ContextVar("research_operation_code", default=None)


def acquire_code_version(package_root=None):
    """Acquire once at an operation boundary; never cache mutable disk state globally.

    The compact reference is deliberately readable, not SHA256(commit). Dirty
    provenance covers tracked changes and non-ignored untracked files under the
    package. Preserve the checkout/diff separately to reproduce a dirty run.
    """
    root = Path(package_root) if package_root is not None else Path(__file__).resolve().parents[1]
    env = dict(os.environ, GIT_OPTIONAL_LOCKS="0")
    def git(*args):
        return subprocess.run(["git", "-C", str(root), *args], check=True,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env).stdout
    try:
        # This distribution's source layout is <checkout>/backtest. A wheel under
        # an unrelated checkout must not borrow the enclosing repository's HEAD.
        if root.name != "backtest" or not (root.parent / ".git").exists():
            raise ValueError("package not tracked in this checkout")
        status = git("status", "--porcelain=v2", "--branch", "-z", "--untracked-files=all", "--", ".")
        records = status.split(b"\0")
        head = next(r.decode().split(" ", 2)[2] for r in records if r.startswith(b"# branch.oid "))
        if not re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", head):
            raise ValueError("unborn Git HEAD")
        if not any(r and not r.startswith(b"# ") for r in records):
            return "GIT_CLEAN:" + head
        diff = git("diff", "HEAD", "--binary", "--no-ext-diff", "--", ".")
        digest = hashlib.sha256(diff)
        for name in sorted(git("ls-files", "--others", "--exclude-standard", "-z").split(b"\0")):
            if name:
                payload = (root / os.fsdecode(name)).read_bytes()
                digest.update(name + b"\0" + str(len(payload)).encode() + b"\0" + payload)
        return "GIT_DIRTY:" + head + ":" + digest.hexdigest()
    except (OSError, ValueError, subprocess.CalledProcessError):
        try:
            dist = metadata.distribution("microstructure-backtest")
            installed = Path(dist.locate_file("backtest")).resolve()
            if installed == root.resolve() and dist.version:
                return "PACKAGED_VERSION:microstructure-backtest:" + dist.version
        except metadata.PackageNotFoundError:
            pass
        return "UNKNOWN"


def validate_code_version(value):
    if not isinstance(value, str) or not (value == "UNKNOWN" or
        re.fullmatch(r"GIT_CLEAN:[0-9a-f]{40}(?:[0-9a-f]{24})?", value) or
        re.fullmatch(r"GIT_DIRTY:[0-9a-f]{40}(?:[0-9a-f]{24})?:[0-9a-f]{64}", value) or
        re.fullmatch(r"PACKAGED_VERSION:microstructure-backtest:[A-Za-z0-9.+_-]+", value)):
        raise DiscoveryValidationError("invalid V2 research code version")
    return value


def runtime_code():
    return _operation_code.get() or acquire_code_version()


def git_code_identity():
    """Use the existing trial CodeIdentity; formal Git sessions require known HEAD."""
    parts = runtime_code().split(":")
    if parts[0] not in {"GIT_CLEAN", "GIT_DIRTY"}:
        raise DiscoveryValidationError("formal Shadow trial requires Git code identity; use a source checkout")
    return CodeIdentity(parts[1], parts[0] == "GIT_DIRTY", parts[2] if len(parts) == 3 else None)


def research_operation(function):
    """Nested work shares one acquired code version for this synchronous operation."""
    @wraps(function)
    def call(*args, **kwargs):
        if _operation_code.get() is not None:
            return function(*args, **kwargs)
        token = _operation_code.set(acquire_code_version())
        try:
            return function(*args, **kwargs)
        finally:
            _operation_code.reset(token)
    return call

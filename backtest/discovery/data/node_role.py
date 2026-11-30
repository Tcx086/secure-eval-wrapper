"""Application authority; deployment ACLs must additionally protect factual roots."""
from dataclasses import dataclass
import json
import os
import stat
from pathlib import Path, PurePosixPath, PureWindowsPath


def linked(path):
    return path.is_symlink() or (path.exists() and bool(getattr(path.lstat(), "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT))


def relative_parts(relative):
    if (not isinstance(relative, str) or not relative or "\\" in relative or ":" in relative
            or relative.startswith("/") or any(p in {"", ".", ".."} for p in relative.split("/"))
            or any(p.endswith((".", " ")) or PureWindowsPath(p).is_reserved() for p in relative.split("/"))
            or any(ord(c) < 32 or c in '<>"|?*' for c in relative)):
        raise ValueError("invalid portable relative path")
    return PurePosixPath(relative).parts


def contained(root, relative):
    """Portable paths: reject aliases, Windows syntax and links on every host."""
    parts = relative_parts(relative)
    root = Path(root).resolve()
    path = root
    for part in parts:
        path /= part
        if linked(path):
            raise ValueError("publication links are forbidden")
    if not path.resolve().is_relative_to(root):
        raise ValueError("path escapes root")
    return path


def require_factual_write(path):
    # Unconfigured historical single-node callers retain their Collector behavior.
    # Two-node launchers MUST set MICROSTRUCTURE_ROLE; unknown values fail closed.
    if os.environ.get("MICROSTRUCTURE_ROLE", "COLLECTOR") != "COLLECTOR":
        raise PermissionError("factual writes require COLLECTOR role")
    original = path
    path = Path(path).resolve()
    if any((p / "PUBLISHED.json").exists() for p in (path, *path.parents)):
        raise PermissionError("PUBLISHED bundles are immutable")
    from .linux_storage import admit_paths
    admit_paths([original])


@dataclass(frozen=True)
class NodeRoots:
    role: str
    datasets: Path
    artifacts: Path | None = None
    cache: Path | None = None
    factual: Path | None = None
    staging: Path | None = None

    def __post_init__(self):
        if self.role not in {"COLLECTOR", "RESEARCH"}:
            raise ValueError("explicit COLLECTOR or RESEARCH role required")
        if self.role == "COLLECTOR":
            from .linux_storage import admit_paths
            admit_paths([p for p in (self.datasets, self.factual, self.staging) if p is not None])
        for name in ("datasets", "artifacts", "cache", "factual", "staging"):
            value = getattr(self, name)
            if value is not None:
                object.__setattr__(self, name, Path(value).resolve())
        if self.role == "RESEARCH" and (self.factual is not None or self.staging is not None or self.artifacts is None):
            raise ValueError("RESEARCH requires artifacts and prohibits factual/staging roots")
        if self.role == "COLLECTOR" and (self.factual is None or self.staging is None):
            raise ValueError("COLLECTOR requires factual and private staging roots")
        paths = [getattr(self, n) for n in ("datasets", "artifacts", "cache", "factual", "staging") if getattr(self, n) is not None]
        if any(a.is_relative_to(b) or b.is_relative_to(a) for i, a in enumerate(paths) for b in paths[i+1:]):
            raise ValueError("node roots must be disjoint")

    @classmethod
    def from_file(cls, path):
        return cls(**json.loads(Path(path).read_text(encoding="utf8")))

    def require(self, role):
        if self.role != role or os.environ.get("MICROSTRUCTURE_ROLE", role) != role:
            raise PermissionError(f"operation requires {role} role")

    def output(self, relative, *, cache=False):
        self.require("RESEARCH")
        root = self.cache if cache else self.artifacts
        if root is None:
            raise PermissionError("output root not configured")
        # Revalidate placement in case a parent was replaced by a link after setup.
        if root.resolve() != root or self.datasets.resolve() != self.datasets:
            raise PermissionError("configured root placement changed")
        target = contained(root, relative)
        target.parent.mkdir(parents=True, exist_ok=True)
        return target

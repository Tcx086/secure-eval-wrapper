"""Qualification-only parent readiness. Never creates a capture run leaf.

prepare persists an operational manifest/root freeze; dispatch rechecks it before
calling the existing Windows owner adapter. Neither is a full qualification gate.
"""
import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import tempfile
import uuid

REPO = Path(__file__).resolve().parents[2]


class Rejected(ValueError):
    def __init__(self, reason, message):
        super().__init__(message)
        self.reason = reason


def absolute(value):
    path = Path(value)
    if not path.is_absolute() or ".." in path.parts:
        raise Rejected("ROOT_CONTAINMENT_FAILED", f"absolute path without traversal required: {path}")
    return path


def directory_chain(path):
    """Reject aliases, including dangling links and Windows junction/reparse points."""
    for part in reversed((path, *path.parents)):
        try:
            info = part.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400):
            raise Rejected("ROOT_CONTAINMENT_FAILED", f"linked/reparse directory component: {part}")
        if not stat.S_ISDIR(info.st_mode):
            raise Rejected("ROOT_COLLISION", f"directory component is not a directory: {part}")
    return path.resolve()


def absent(path):
    try:
        path.lstat()  # exists() would miss a dangling symlink.
    except FileNotFoundError:
        return
    raise Rejected("ROOT_COLLISION", f"single-use path already exists: {path}")


def paths(manifest):
    if manifest.get("mode") != "v2-capture" or type(manifest.get("duration_ms")) is not int or manifest["duration_ms"] != 14_400_000:
        raise Rejected("ROOT_CONFIG_INVALID", "requires a four-hour V2 qualification manifest")
    if not re.fullmatch(r"s-[0-9a-f]{16}", manifest.get("run_id", "")):
        raise Rejected("ROOT_CONFIG_INVALID", "requires a fresh short smoke ID")
    values = {key: absolute(manifest[key]) for key in
              ("authority_anchor", "smoke_base", "run_root", "qualification_root", "evidence_root")}
    anchor = directory_chain(values["authority_anchor"])
    if not anchor.is_dir():
        raise Rejected("ROOT_PARENT_UNAVAILABLE", "authority anchor must already exist")
    for key, value in values.items():
        resolved = directory_chain(value)
        if not value.is_relative_to(values["authority_anchor"]) or not resolved.is_relative_to(anchor):
            raise Rejected("ROOT_CONTAINMENT_FAILED", f"{key} is outside the authority anchor")
        values[key] = resolved
    base, root, evidence = (values[k] for k in ("smoke_base", "run_root", "qualification_root"))
    if base == anchor or root == base or not root.is_relative_to(base) or root.name != manifest["run_id"]:
        raise Rejected("ROOT_CONTAINMENT_FAILED", "run leaf must be beneath the approved base")
    if evidence == anchor or evidence.is_relative_to(base) or base.is_relative_to(evidence):
        raise Rejected("ROOT_CONTAINMENT_FAILED", "qualification evidence and capture base must be disjoint")
    if values["evidence_root"] != evidence / "owner":
        raise Rejected("ROOT_CONFIG_INVALID", "owner evidence must be qualification_root/owner")
    for target in (root, values["evidence_root"], Path(str(values["evidence_root"]) + ".lifetime")):
        absent(target)
    return values


def ensure_parent(anchor, target):
    # ponytail: trusted operator-owned anchor, not a hostile multi-user sandbox.
    # Revalidate each component; no recursive mkdir and no arbitrary ancestors.
    current = anchor
    for component in target.relative_to(anchor).parts:
        current = current / component
        if not directory_chain(current).is_relative_to(anchor):
            raise Rejected("ROOT_CONTAINMENT_FAILED", "parent changed during creation")
        current.mkdir(exist_ok=True)
        if not directory_chain(current).is_relative_to(anchor):
            raise Rejected("ROOT_CONTAINMENT_FAILED", "parent changed after creation")


def admit(manifest):
    result = subprocess.run([manifest["node"], "--import", (REPO / "runtime/node_modules/tsx/dist/loader.mjs").as_uri(),
                             str(REPO / "runtime/src/cli.ts"), "microstructure-v2-path-preflight",
                             "--root", manifest["run_root"], "--run-id", manifest["run_id"]],
                            capture_output=True, text=True, timeout=30,
                            env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1", "TSX_DISABLE_CACHE": "1"})
    if result.returncode:
        message = (result.stdout + result.stderr)[-32768:]
        reason = "PATH_BUDGET_EXCEEDED" if "V2_PATH_BUDGET_EXCEEDED" in message else "ROOT_CONFIG_INVALID"
        raise Rejected(reason, message)
    report = json.loads(result.stdout)
    if report.get("result") != "PASS":
        raise Rejected("PATH_BUDGET_EXCEEDED", str(report))
    return report


def capacity_floor():
    trade = json.loads((REPO / "runtime/config/research-first-capture-v2.json").read_text())
    l2 = json.loads((REPO / "runtime/config/l2-research-capture-v1.json").read_text())
    return max(trade["disk"]["minimum_free_bytes"], l2.get("storage", {}).get("minimum_free_bytes", 5 * 1024**3))


def writable(directory):
    fd, name = tempfile.mkstemp(prefix=".v2-root-probe-", dir=directory)
    try:
        with os.fdopen(fd, "w+b") as handle:
            handle.write(b"v2-root-readiness\n")
            handle.flush()
            os.fsync(handle.fileno())
            handle.seek(0)
            if handle.read() != b"v2-root-readiness\n":
                raise OSError("root write/read probe mismatch")
    finally:
        Path(name).unlink()  # Only the artifact created by this invocation.


def readiness(manifest):
    before = paths(manifest)
    admission = admit(manifest)  # Read-only, before any parent creation.
    minimum = capacity_floor()
    volumes = []
    for parent in dict.fromkeys((before["run_root"].parent, before["qualification_root"].parent)):
        ensure_parent(before["authority_anchor"], parent)
        writable(parent)
        free = shutil.disk_usage(parent).free
        if free < minimum:
            raise Rejected("ROOT_CAPACITY_FAILED", f"{parent}: {free} free bytes; requires {minimum}")
        volumes.append({"path": str(parent), "free_bytes": free, "minimum_free_bytes": minimum})
    if paths(manifest) != before:
        raise Rejected("ROOT_CONTAINMENT_FAILED", "paths changed during readiness")
    return {"result": "PASS", "path_admission": admission, "volumes": volumes,
            "run_leaf_absent": True, "acquisition_started": False}


def save_new(path, value):
    with path.open("x", encoding="utf-8") as handle:
        json.dump(value, handle, indent=2)
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())


def source_snapshot():
    files = [Path(__file__), REPO / "runtime/scripts/prepare-v2-smoke.ts",
             REPO / "runtime/config/research-first-capture-v2.json", REPO / "runtime/config/l2-research-capture-v1.json"]
    return {str(file.relative_to(REPO)): hashlib.sha256(file.read_bytes()).hexdigest() for file in files}


def dispatch_owner(manifest, manifest_path):
    if os.name != "nt":
        raise Rejected("OWNER_ADAPTER_UNAVAILABLE", "existing Scheduler owner dispatch requires Windows")
    return subprocess.run([manifest["powershell"], "-NoProfile", "-File",
                           str(REPO / "runtime/scripts/start-owned-lifetime.ps1"), "-Manifest", str(manifest_path)],
                          check=True, creationflags=subprocess.CREATE_NO_WINDOW)


def perform(manifest, diagnostics, *, dispatch=False, manifest_path=None):
    # Diagnostics is an already-provisioned operator location. Never create it
    # from unvalidated capture input, and never publish rejection inside a run.
    diagnostics = absolute(diagnostics)
    directory_chain(diagnostics)
    if not diagnostics.is_dir():
        raise Rejected("ROOT_PARENT_UNAVAILABLE", "existing operational diagnostics directory required")
    try:
        proposed = Path(manifest["run_root"]).resolve()
    except (KeyError, TypeError, OSError, RuntimeError):
        proposed = None  # The checked path walk below records the rejection.
    if proposed is not None and diagnostics.resolve().is_relative_to(proposed):
        raise Rejected("ROOT_CONTAINMENT_FAILED", "diagnostics must be outside the run namespace")
    record = {"utc": datetime.now(timezone.utc).isoformat(),
              "run_id": manifest.get("run_id") if isinstance(manifest, dict) else None, "acquisition_started": False}
    try:
        if not isinstance(manifest, dict):
            raise Rejected("ROOT_CONFIG_INVALID", "manifest must be a JSON object")
        locations = paths(manifest)
        output = locations["qualification_root"] / "launch-manifest.json"
        freeze = locations["qualification_root"] / "root-readiness.json"
        if dispatch:
            if absolute(manifest_path) != output:
                raise Rejected("ROOT_CONFIG_INVALID", "dispatch requires the prepared manifest location")
            frozen = json.loads(freeze.read_text())
            digest = hashlib.sha256(output.read_bytes()).hexdigest()
            if (json.loads(output.read_text()) != manifest or frozen["manifest_sha256"] != digest
                    or frozen["source_snapshot"] != source_snapshot()):
                raise Rejected("ROOT_CONFIG_INVALID", "root readiness freeze changed; prepare a fresh qualification")
            if os.name != "nt":
                raise Rejected("OWNER_ADAPTER_UNAVAILABLE", "Scheduler dispatch is Windows-only; readiness is portable")
        else:
            absent(locations["qualification_root"])
        report = readiness(manifest)
        if not dispatch:
            paths(manifest)
            locations["qualification_root"].mkdir()  # Exclusive operational namespace, never R.
            paths(manifest)
            save_new(output, manifest)
            save_new(freeze, {**report, "manifest_sha256": hashlib.sha256(output.read_bytes()).hexdigest(),
                              "source_snapshot": source_snapshot()})
        save_new(diagnostics / f"root-ready-{uuid.uuid4().hex}.json", {**record, **report})
        paths(manifest)  # Last prerequisite immediately before handing off to owner.
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
        reason = getattr(error, "reason", None) or (
            "ROOT_PERMISSION_DENIED" if isinstance(error, PermissionError) else
            "ROOT_COLLISION" if isinstance(error, (FileExistsError, NotADirectoryError)) else
            "ROOT_PARENT_UNAVAILABLE" if isinstance(error, FileNotFoundError) else "ROOT_CONFIG_INVALID")
        save_new(diagnostics / f"launch-rejected-{uuid.uuid4().hex}.json",
                 {**record, "classification": "LAUNCH_REJECTED", "reason": reason, "message": str(error)})
        raise Rejected(reason, str(error)) from error
    # Once dispatch is invoked, its failures belong to the existing owner lifecycle.
    if dispatch:
        dispatch_owner(manifest, output)
    return {**report, "manifest": str(output), "root_freeze": str(freeze)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("prepare", "dispatch"))
    parser.add_argument("manifest", type=Path)
    parser.add_argument("--diagnostics", required=True, type=Path)
    args = parser.parse_args()
    manifest = json.loads(args.manifest.read_text(encoding="utf-8-sig"))
    result = perform(manifest, args.diagnostics, dispatch=args.action == "dispatch", manifest_path=args.manifest)
    if args.action == "prepare":
        print(json.dumps(result))
    # Dispatch preserves the existing owner's single JSON stdout document.


if __name__ == "__main__":
    main()
